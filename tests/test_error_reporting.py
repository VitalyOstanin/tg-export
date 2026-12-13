"""Ошибки должны быть видны: в логе, в сводке и в тексте сообщения.

Раньше сбой отдельного файла попадал только в счётчик, а причина не
восстанавливалась ни при каком уровне логирования: исключение перехватывалось
и превращалось в строку списка, минуя logging.
"""

import asyncio
import contextlib
import logging
import signal
import stat
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner
from conftest import make_chat

from tg_export.cli import common as cli_common
from tg_export.exporter import Exporter, ExportStats, chat_error_line


def _exporter(**over) -> Exporter:
    """Exporter на подставных зависимостях: тестируется только обработка ошибок."""
    parts = {
        "api": MagicMock(),
        "state": MagicMock(),
        "config": MagicMock(),
        "renderer": MagicMock(),
        "downloader": MagicMock(),
        "account": "acc",
        "quiet": True,
    }
    parts.update(over)
    return Exporter(**parts)  # pyright: ignore[reportArgumentType]


@pytest.mark.asyncio
async def test_a_media_failure_reaches_the_log_with_its_context(tmp_path, caplog):
    """«Errors: 137» без единой записи в логе не поддаётся расследованию."""
    downloader = MagicMock()
    downloader.download = AsyncMock(side_effect=OSError("connection dropped"))
    exporter = _exporter(downloader=downloader)

    msg = MagicMock()
    msg.id = 42
    msg.media = MagicMock()
    stats = ExportStats()

    with caplog.at_level(logging.WARNING, logger="tg_export.exporter"):
        await exporter._process_media(msg, MagicMock(), tmp_path, stats, chat_id=555)

    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert records, "ошибка скачивания нигде не залогирована"
    text = records[0].getMessage()
    assert "42" in text and "555" in text, f"нет идентификаторов чата и сообщения: {text}"
    assert records[0].exc_info is not None, "трассировка не сохранена"
    assert stats.errors and "OSError" in stats.errors[0], f"тип ошибки потерян: {stats.errors}"


def test_run_appends_media_tracebacks_and_shutdown_status_to_its_log(tmp_path, monkeypatch, caplog):
    from tg_export.cli import export as cli_export
    from tg_export.cli import main
    from tg_export.config import Config
    from tg_export.errors import EXIT_FAILURE, EXIT_SIGINT

    cfg = Config()
    log_path = tmp_path / "export.log"
    monkeypatch.setattr(cli_common, "resolve_output", lambda *_: ("demo", cfg, tmp_path))
    monkeypatch.setattr(cli_common, "account_manager", MagicMock())
    monkeypatch.setattr(cli_export, "_takeout_for_run", AsyncMock(return_value=False))
    monkeypatch.setattr(cli_export, "_report_export_result", AsyncMock())
    monkeypatch.setattr("tg_export.catalog.fetch_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr("tg_export.html.renderer.HtmlRenderer.setup", MagicMock())
    downloader = MagicMock()
    downloader.download = AsyncMock(side_effect=FileNotFoundError("staged photo"))
    monkeypatch.setattr(cli_export, "_build_downloader", lambda *_: downloader)
    monkeypatch.setattr(cli_export, "_close_downloader", AsyncMock())

    @contextlib.asynccontextmanager
    async def connected_api(_account):
        yield MagicMock(), "demo"

    async def export_media(exporter, **_kwargs):
        msg = MagicMock(id=42, media=MagicMock())
        stats = ExportStats()
        await exporter._process_media(msg, MagicMock(), tmp_path, stats, chat_id=555)
        return stats

    async def interrupt_export(exporter, **_kwargs):
        exporter._shutdown_signal = signal.SIGINT
        raise asyncio.CancelledError

    monkeypatch.setattr(cli_common, "connected_api", connected_api)
    runner = CliRunner()
    terminal_handlers = logging.getLogger().handlers.copy()
    monkeypatch.setattr(Exporter, "run", export_media)

    with caplog.at_level(logging.WARNING):
        first = runner.invoke(main, ["run", "--account", "demo"])
    assert first.exit_code == EXIT_FAILURE, first.exception
    initial_log = log_path.read_text(encoding="utf-8")
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    assert "Export started: account=demo" in initial_log
    assert "Media error: chat_id=555 msg_id=42" in initial_log
    assert "Traceback (most recent call last):" in initial_log
    assert "FileNotFoundError: staged photo" in initial_log
    assert "Export finished: account=demo exit_code=1" in initial_log
    assert "Media error: chat_id=555 msg_id=42" in caplog.text
    assert logging.getLogger().handlers == terminal_handlers

    monkeypatch.setattr(Exporter, "run", interrupt_export)
    second = runner.invoke(main, ["run", "--account", "demo"])
    assert second.exit_code == EXIT_SIGINT, second.exception
    interrupted_log = log_path.read_text(encoding="utf-8")
    assert interrupted_log.startswith(initial_log)
    assert "Export cancellation requested: account=demo" in interrupted_log
    assert "Export finished: account=demo exit_code=130" in interrupted_log
    assert logging.getLogger().handlers == terminal_handlers


def test_the_error_line_names_the_exception_type():
    """У TimeoutError и ValueError пустой str(), и строка обрывалась на двоеточии."""
    assert "TimeoutError" in chat_error_line("Chat", TimeoutError(), chat_id=1)
    assert "KeyError" in chat_error_line("Chat", KeyError("peer_id"), chat_id=1)
    line = chat_error_line("Chat", ConnectionResetError(104, "Connection reset"), chat_id=1)
    assert "ConnectionResetError" in line and "Connection reset" in line


@pytest.mark.asyncio
async def test_failed_userpics_are_counted_next_to_the_saved_ones(tmp_path):
    """`exported: 10 profile photos` при 50 несохранённых выглядит как полнота."""
    printed = []

    async def iter_userpics():
        for _ in range(3):
            yield MagicMock()

    api = MagicMock()
    api.iter_userpics = iter_userpics
    api.client.download_media = AsyncMock(
        side_effect=[str(tmp_path / "photo_1.jpg"), OSError("no"), OSError("no")]
    )
    renderer = MagicMock()
    renderer.output_dir = tmp_path
    exporter = _exporter(api=api, renderer=renderer, quiet=False)
    exporter._status_print = lambda *args, **kwargs: printed.append(str(args[0]))

    await exporter._export_userpics()

    assert printed, "строка итога не напечатана"
    assert "1 profile photos" in printed[-1]
    assert "2 failed" in printed[-1], f"неудачи не показаны: {printed[-1]}"


def test_an_unexpected_error_is_reported_as_a_line_not_a_traceback(monkeypatch, capsys):
    """Трассировка ложится поверх незакрытого прогресс-бара и читается как поломка."""
    from tg_export import cli

    monkeypatch.setattr(cli_common, "_DEBUG", False)
    monkeypatch.setattr(cli.main, "main", MagicMock(side_effect=RuntimeError("socket closed")))

    with pytest.raises(SystemExit) as exit_info:
        cli.run_cli()

    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert "RuntimeError" in err and "socket closed" in err, err
    assert "--debug" in err, "нет подсказки, как получить трассировку"
    assert "Traceback" not in err


def test_debug_does_not_turn_on_the_libraries_own_logging():
    """--debug заявлен как «показать всё своё», а топил собственные записи чужими.

    telethon логирует каждый пакет MTProto, aiosqlite -- каждый запрос; на их
    фоне три десятка собственных debug-записей не найти.
    """
    try:
        level, include_libraries = cli_common.resolve_log_level(debug=True, log_level=None)
        assert (level, include_libraries) == (logging.DEBUG, False)

        cli_common.quiet_third_party_loggers(level, include_libraries=include_libraries)
        assert logging.getLogger("telethon").level == logging.WARNING
        assert logging.getLogger("aiosqlite").level == logging.WARNING
    finally:
        for name in cli_common._THIRD_PARTY_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)


def test_the_all_suffix_lifts_the_libraries_too():
    """Полный вывод библиотек должен оставаться доступным -- отдельным словом."""
    try:
        level, include_libraries = cli_common.resolve_log_level(debug=False, log_level="DEBUG:all")
        assert (level, include_libraries) == (logging.DEBUG, True)

        cli_common.quiet_third_party_loggers(level, include_libraries=include_libraries)
        assert logging.getLogger("telethon").level == logging.DEBUG
    finally:
        for name in cli_common._THIRD_PARTY_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)


@pytest.mark.asyncio
async def test_pages_are_not_rebuilt_when_the_chat_did_not_change(tmp_path):
    """Рендер шёл безусловно: страницы всех месяцев перерисовывались каждый запуск.

    Инкрементальный запуск, не добавивший ни одного сообщения и ни одного файла,
    всё равно удалял готовые страницы и собирал их заново -- по загрузке месяца
    из SQLite и разбору JSON каждого сообщения на каждую страницу.
    """
    from tg_export.exporter import ExportStats

    state = MagicMock()
    state.list_message_months = AsyncMock(return_value=["2024-01"])
    exporter = _exporter(state=state)

    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    (chat_dir / "messages_2024-01.html").write_text("<html>", encoding="utf-8")
    # messages.html пишется последним и только при полностью отрисованном
    # чате -- это и есть признак законченного рендера.
    (chat_dir / "messages.html").write_text("<html>", encoding="utf-8")

    stats = ExportStats()
    stats.begin_chat(messages_in_db=10, messages_total=10)
    chat = MagicMock(id=1, name="Chat")

    await exporter._render_chat_html(chat, chat_dir, stats)

    state.list_message_months.assert_not_awaited()


@pytest.mark.asyncio
async def test_pages_are_rebuilt_when_a_message_arrived(tmp_path):
    """Новое сообщение обязано попасть на страницу -- пропуск рендера тут недопустим."""
    from tg_export.exporter import ExportStats

    state = MagicMock()
    state.list_message_months = AsyncMock(return_value=[])
    exporter = _exporter(state=state)

    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    (chat_dir / "messages_2024-01.html").write_text("<html>", encoding="utf-8")

    stats = ExportStats()
    stats.begin_chat(messages_in_db=10, messages_total=10)
    stats.messages_exported += 1
    chat = MagicMock(id=1, name="Chat")

    await exporter._render_chat_html(chat, chat_dir, stats)

    state.list_message_months.assert_awaited_once()


@pytest.mark.asyncio
async def test_pages_are_built_when_they_are_missing(tmp_path):
    """Пустой каталог чата -- страницы нужно собрать, даже если ничего не пришло."""
    from tg_export.exporter import ExportStats

    state = MagicMock()
    state.list_message_months = AsyncMock(return_value=[])
    exporter = _exporter(state=state)

    stats = ExportStats()
    stats.begin_chat(messages_in_db=10, messages_total=10)

    await exporter._render_chat_html(MagicMock(id=1, name="Chat"), tmp_path / "absent", stats)

    state.list_message_months.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_full_disk_stops_the_run_instead_of_being_counted_per_file(tmp_path):
    """Кончившееся место -- причина остановить прогон, а не отказ одного файла.

    Пока DiskSpaceError забирал общий `except Exception`, ветка остановки в
    _export_chat_entry была недостижима: прогон шёл по всем оставшимся
    сообщениям, ничего не скачивая, и складывал в сводку десятки тысяч
    одинаковых строк «Media error ...».
    """
    from tg_export.media import DiskSpaceError

    downloader = MagicMock()
    downloader.download = AsyncMock(side_effect=DiskSpaceError("Free space less than 5 GB"))
    exporter = _exporter(downloader=downloader)

    msg = MagicMock()
    msg.id = 42
    msg.media = MagicMock()
    stats = ExportStats()

    with pytest.raises(DiskSpaceError):
        await exporter._process_media(msg, MagicMock(), tmp_path, stats, chat_id=555)

    assert not stats.errors, f"нехватка места учтена как отказ одного файла: {stats.errors}"


@pytest.mark.asyncio
async def test_the_chat_loop_is_told_to_stop_when_the_disk_is_full(tmp_path):
    """Возврат False из _export_chat_entry -- то, чем прерывается цикл по чатам."""
    from tg_export.media import DiskSpaceError

    state = MagicMock()
    state.cache_catalog = AsyncMock()
    exporter = _exporter(state=state)
    exporter.export_chat = AsyncMock(side_effect=DiskSpaceError("Free space less than 5 GB"))
    exporter._cleanup_orphaned_files = AsyncMock()
    exporter.downloader.tdesktop_indexes = []

    chat = MagicMock(id=1, folder=None, is_left=False, is_archived=False)
    # `name` -- служебный аргумент конструктора MagicMock, задаётся отдельно.
    chat.name = "Chat"
    chat.type.value = "private"
    chat.messages_count = 1
    stats = ExportStats()

    keep_going = await exporter._export_chat_entry(
        chat, MagicMock(), tmp_path, stats, MagicMock(), MagicMock()
    )

    assert keep_going is False, "цикл по чатам продолжился при заполненном диске"
    assert stats.errors and "Free space" in stats.errors[0], f"причина остановки не записана: {stats.errors}"


@pytest.mark.asyncio
async def test_a_failed_global_section_is_recorded_and_the_rest_go_on():
    """Отказ подвыгрузки обязан попасть в сводку и в код возврата.

    Код возврата и блок «Errors:» считаются по stats.errors, а шесть блоков
    фазы глобальных данных только писали в журнал: прогон, где не выгрузились
    ни контакты, ни сессии, ни аватары, завершался нулём и печатал
    «Export complete».
    """
    from tg_export.config import Config

    config = Config(
        personal_info=False,
        contacts=True,
        sessions=True,
        userpics=False,
        stories=False,
        profile_music=False,
    )
    exporter = _exporter(config=config)
    exporter._export_contacts = AsyncMock(side_effect=RuntimeError("no connection"))
    exporter._export_sessions = AsyncMock()
    stats = ExportStats()

    await exporter.export_global_data(stats)

    assert exporter._export_sessions.await_count == 1, "отказ одной секции прервал остальные"
    assert stats.errors, "отказ подвыгрузки не попал в сводку и не изменит код возврата"
    assert "contacts" in stats.errors[0] and "RuntimeError" in stats.errors[0], (
        f"по записи не видно, что именно не выгрузилось: {stats.errors}"
    )


@pytest.mark.asyncio
async def test_a_failure_of_the_global_phase_itself_is_recorded_too():
    """Перехват вокруг всей фазы считался по тому же списку, но в него не писал."""
    exporter = _exporter()
    exporter.export_global_data = AsyncMock(side_effect=RuntimeError("takeout expired"))
    stats = ExportStats()

    await exporter._run_global_data_phase(stats)

    assert stats.errors and "RuntimeError" in stats.errors[0], (
        f"отказ фазы не отражён ни в сводке, ни в коде возврата: {stats.errors}"
    )


@pytest.mark.asyncio
async def test_rerender_rebuilds_pages_that_no_new_message_would_touch(tmp_path):
    """После обновления шаблонов страницы чата без новых сообщений не пересобирались.

    Пропуск рендера неизменившегося чата означает, что выгрузка остаётся
    разнородной: часть чатов собрана прежней версией шаблона. Пересборку
    запрашивает `run --rerender`.
    """
    from tg_export.exporter import ExportStats

    state = MagicMock()
    state.list_message_months = AsyncMock(return_value=[])
    exporter = _exporter(state=state)
    exporter._rerender = True

    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    (chat_dir / "messages_2024-01.html").write_text("<html>", encoding="utf-8")
    (chat_dir / "messages.html").write_text("<html>", encoding="utf-8")

    stats = ExportStats()
    stats.begin_chat(messages_in_db=10, messages_total=10)

    await exporter._render_chat_html(MagicMock(id=1, name="Chat"), chat_dir, stats)

    assert state.list_message_months.await_count == 1, "рендер пропущен вопреки --rerender"


def test_a_database_failure_in_purge_is_not_read_as_a_missing_chat(tmp_path, account_env, monkeypatch):
    """Разбор идентификатора и запрос к каталогу делили один `except ValueError`.

    aiosqlite возбуждает `ValueError("Connection closed")` при закрытом
    соединении, и такой отказ уводил выполнение в поиск по имени с
    аргументом-числом: пользователь получал «No chats found matching '42'»
    вместо настоящей причины и код 1, как при опечатке в идентификаторе.
    """
    from click.testing import CliRunner

    from tg_export.cli import main

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / ".tg-export-state.db").write_bytes(b"")
    (account_env / "acc.yaml").write_text(f"output:\n  path: {out_dir}\n")

    state = MagicMock()
    state.__aenter__ = AsyncMock(return_value=state)
    state.__aexit__ = AsyncMock(return_value=False)
    state.get_catalog_entry = AsyncMock(side_effect=ValueError("Connection closed"))
    state.find_chat_by_name = AsyncMock(return_value=[])
    monkeypatch.setattr("tg_export.state.ExportState", lambda *a, **k: state)

    result = CliRunner().invoke(main, ["purge", "42"])

    assert isinstance(result.exception, ValueError), result.output
    assert "No chats found" not in result.output, result.output


@pytest.mark.asyncio
async def test_a_permanent_os_error_is_not_retried(tmp_path, monkeypatch):
    """Повтор осмыслен для сетевого сбоя, а не для отказа файловой системы.

    `OSError` попал в список преходящих ошибок целиком, вместе с «нет места»,
    «нет прав» и «файловая система только для чтения»: каждый такой файл
    проходил три попытки с ожиданием 2**attempt секунд, то есть исчерпание
    места превращалось в долгий холостой проход по всему каталогу.
    """
    import errno

    from tg_export.config import MediaConfig
    from tg_export.media import MediaDownloader

    attempts = 0

    async def download_media(tl_message, target_dir, progress_cb=None):
        nonlocal attempts
        attempts += 1
        raise OSError(errno.EACCES, "Permission denied")

    api = MagicMock()
    api.download_media = download_media
    cfg = MediaConfig(types=["all"], max_file_size_bytes=1024, concurrent_downloads=1)
    downloader = MediaDownloader(api, MagicMock(), cfg, min_free_bytes=0)

    slept: list[float] = []
    monkeypatch.setattr("tg_export.media.asyncio.sleep", AsyncMock(side_effect=lambda d: slept.append(d)))

    tl_message = MagicMock()
    tl_message.id = 7
    tl_message.file = None

    with pytest.raises(OSError):
        await downloader._download_with_retry(tl_message, tmp_path)

    assert attempts == 1, f"попыток: {attempts}"
    assert not slept, f"ожидание перед повтором непреходящей ошибки: {slept}"


@pytest.mark.asyncio
async def test_a_cancelled_open_releases_the_lock_and_the_connection(tmp_path, monkeypatch):
    """Второй Ctrl+C отменяет задачу, а CancelledError -- не наследник Exception.

    Отмена между захватом блокировки и концом open() оставляла блокировку
    взятой, а соединение -- открытым: `__aenter__` не завершился, поэтому
    стек ресурсов его не зарегистрировал и закрыть уже не мог. Поток aiosqlite
    висел до конца процесса.
    """
    import asyncio

    from tg_export.state import ExportState

    state = ExportState(tmp_path / "state.db")

    async def cancelled(self):
        raise asyncio.CancelledError

    monkeypatch.setattr(ExportState, "_apply_pragmas", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await state.open()

    assert state._db is None, "соединение осталось открытым"
    assert not state._lock.held, "блокировка осталась взятой"


@pytest.mark.asyncio
async def test_a_failed_close_still_releases_the_lock(tmp_path, caplog):
    """Отказ закрытия оставлял блокировку взятой и соединение неочищенным."""
    from tg_export.state import ExportState

    state = ExportState(tmp_path / "state.db")
    await state.open()

    broken = MagicMock()
    broken.close = AsyncMock(side_effect=RuntimeError("WAL flush failed"))
    real_db, state._db = state._db, broken
    assert real_db is not None

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="WAL flush failed"):
        await state.close()

    assert state._db is None
    assert not state._lock.held, "блокировка осталась взятой"
    assert any("WAL flush failed" in r.getMessage() for r in caplog.records), caplog.text
    await real_db.close()


def test_a_refused_reuse_says_why(tmp_path, caplog):
    """Отказ переиспользования означает «не удалось», а не «нечего брать».

    `_link_or_copy` возвращал голое `False`, вызывающий делал `continue`, и
    полная повторная загрузка вместо ссылки не объяснялась ничем в журнале --
    при том что соседние ветки того же метода причину записывают.
    """
    from tg_export.media import _link_or_copy

    src = tmp_path / "src.jpg"
    src.write_bytes(b"x")
    dst = tmp_path / "missing-dir" / "dst.jpg"

    with caplog.at_level(logging.DEBUG):
        assert _link_or_copy(src, dst) is False

    assert any("dst.jpg" in r.getMessage() for r in caplog.records), caplog.text


@pytest.mark.asyncio
async def test_a_section_that_cannot_reach_the_server_is_recorded_as_an_error(tmp_path):
    """Две секции из шести гасили отказ своего запроса и завершались нормально.

    Обещание `export_global_data` -- отказ секции не останавливает остальные,
    но попадает в `stats.errors`, откуда считаются код возврата и блок
    «Errors:». Историй и мелодий это обещание не касалось: прогон, не
    достучавшийся до сервера, сообщал успех.
    """
    from tg_export.exporter import Exporter, ExportStats

    api = MagicMock()
    api.get_stories = AsyncMock(side_effect=RuntimeError("stories unavailable"))
    renderer = MagicMock()
    renderer.output_dir = tmp_path
    config = MagicMock()
    config.personal_info = config.contacts = config.sessions = False
    config.userpics = config.profile_music = False
    config.stories = True

    exporter = Exporter(
        api=api,
        state=AsyncMock(),
        config=config,
        renderer=renderer,
        downloader=AsyncMock(),
        account="test",
    )
    stats = ExportStats()

    await exporter.export_global_data(stats)

    assert any("stories" in error for error in stats.errors), stats.errors


@pytest.mark.asyncio
async def test_a_database_that_did_not_close_changes_the_outcome_of_the_run(tmp_path, monkeypatch):
    """Отказ закрытия базы записывался в журнал и там же заканчивался.

    Внешний обработчик в `_run_export` заведён ровно под этот случай, но
    внутренний перехват в `close` до него ничего не доносил: сброс WAL мог не
    пройти, а пользователь читал «Export complete» и код 0. Незакрытая база --
    это потеря последних записей, и прогон обязан сообщить о ней кодом.
    """
    from tg_export.state import ExportState

    state = ExportState(tmp_path / "state.db")
    await state.open()

    broken = MagicMock()
    broken.close = AsyncMock(side_effect=RuntimeError("WAL flush failed"))
    real_db, state._db = state._db, broken
    assert real_db is not None

    with pytest.raises(RuntimeError, match="WAL flush failed"):
        await state.close()

    assert not state._lock.held, "блокировка осталась взятой"
    await real_db.close()


@pytest.mark.asyncio
async def test_a_revoked_session_ends_the_run_instead_of_failing_every_chat(tmp_path, monkeypatch):
    """Отзыв сессии считался отказом одного чата.

    Каталог из сотен чатов проходился целиком, собирая одну и ту же ошибку:
    сессия негодна, и каждый следующий чат отказал бы так же.
    """
    from telethon.errors import AuthKeyUnregisteredError

    from tg_export.exporter import Exporter, ExportStats

    exporter = Exporter(  # pyright: ignore[reportArgumentType]
        api=MagicMock(),
        state=AsyncMock(),
        config=MagicMock(),
        renderer=MagicMock(),
        downloader=MagicMock(),
        account="acc",
        quiet=True,
    )
    monkeypatch.setattr(
        exporter,
        "export_chat",
        AsyncMock(side_effect=AuthKeyUnregisteredError(request=None)),
    )
    monkeypatch.setattr(exporter, "_cleanup_orphaned_files", AsyncMock())
    exporter.downloader.tdesktop_indexes = []

    stats = ExportStats()
    keep_going = await exporter._export_chat_entry(
        make_chat(id=1, name="Чат"),
        MagicMock(),
        tmp_path,
        stats,
        MagicMock(),
        MagicMock(),
    )

    assert keep_going is False, "прогон продолжился на негодной сессии"
    assert any("no longer authorised" in error for error in stats.errors), stats.errors
