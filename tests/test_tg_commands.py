"""Проверки подкоманд tg: messages (показ msg_id) и download (защита от дублей)."""

import asyncio
import contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tg_export.cli import common as cli_common
from tg_export.cli import tg as cli_tg
from tg_export.cli.tg import _download_if_new

# ---------------------------------------------------------------------------
# _download_if_new: deduplication logic
# ---------------------------------------------------------------------------


@pytest.fixture()
def out_dir(tmp_path):
    return tmp_path


def _make_client(out_dir: Path, filename: str, content: bytes) -> AsyncMock:
    """Клиент-заглушка, у которого download_media пишет файл и возвращает его путь."""
    client = AsyncMock()

    async def _download(msg, *, file):
        p = Path(file) / filename
        # Telethon adds (1) suffix if file exists
        n = 0
        while p.exists():
            n += 1
            p = Path(file) / f"{p.stem} ({n}){p.suffix}"
        p.write_bytes(content)
        return str(p)

    client.download_media.side_effect = _download
    return client


class TestDownloadIfNew:
    def test_first_download_succeeds(self, out_dir):
        client = _make_client(out_dir, "doc.pdf", b"A" * 100)
        downloaded = set()
        msg = MagicMock()

        result = asyncio.run(_download_if_new(client, msg, out_dir, downloaded))

        assert result is not None
        assert Path(result).name == "doc.pdf"
        assert (out_dir / "doc.pdf").exists()
        assert len(downloaded) == 1

    def test_duplicate_same_size_removed(self, out_dir):
        """Повторная загрузка файла того же размера распознаётся и удаляется."""
        content = b"A" * 100
        # Pre-existing file
        existing = out_dir / "doc.pdf"
        existing.write_bytes(content)
        downloaded = {existing}

        client = _make_client(out_dir, "doc.pdf", content)
        msg = MagicMock()

        result = asyncio.run(_download_if_new(client, msg, out_dir, downloaded))

        assert result is None
        # Only original file remains, Telethon's (1) copy was removed
        files = list(out_dir.iterdir())
        assert len(files) == 1
        assert files[0].name == "doc.pdf"

    def test_different_size_kept(self, out_dir):
        """Файл другого размера дублем НЕ считается."""
        existing = out_dir / "doc.pdf"
        existing.write_bytes(b"A" * 100)
        downloaded = {existing}

        client = _make_client(out_dir, "doc.pdf", b"B" * 200)
        msg = MagicMock()

        result = asyncio.run(_download_if_new(client, msg, out_dir, downloaded))

        assert result is not None
        assert len(downloaded) == 2
        files = list(out_dir.iterdir())
        assert len(files) == 2

    def test_download_returns_none(self, out_dir):
        """Если client.download_media вернул None, _download_if_new тоже возвращает None."""
        client = AsyncMock()
        client.download_media.return_value = None
        downloaded = set()
        msg = MagicMock()

        result = asyncio.run(_download_if_new(client, msg, out_dir, downloaded))

        assert result is None
        assert len(downloaded) == 0

    def test_preexisting_files_prevent_duplicates(self, out_dir):
        """Набор скачанного, собранный по уже лежащим в каталоге файлам, отсекает дубли."""
        content = b"X" * 50
        (out_dir / "a.docx").write_bytes(content)
        (out_dir / "b.docx").write_bytes(content)
        downloaded = {f for f in out_dir.iterdir() if f.is_file()}

        # Try downloading same-size file
        client = _make_client(out_dir, "c.docx", content)
        msg = MagicMock()

        result = asyncio.run(_download_if_new(client, msg, out_dir, downloaded))

        assert result is None


# ---------------------------------------------------------------------------
# tg messages: msg_id in output
# ---------------------------------------------------------------------------


def _invoke_tg_messages(
    args: list[str], text: str = "hello", media: str | None = None, entities=None, reply_to=None
):
    """Выполнить `tg messages` поверх заглушки API, отдающей одно сообщение."""
    from click.testing import CliRunner

    from tg_export.cli import main

    mock_entity = MagicMock()
    mock_entity.title = "Test Chat"

    mock_msg = MagicMock()
    mock_msg.id = 42
    mock_msg.date = MagicMock()
    mock_msg.date.strftime.return_value = "2026-01-01 12:00"
    mock_msg.sender = MagicMock()
    mock_msg.sender.first_name = "Alice"
    mock_msg.sender.last_name = ""
    mock_msg.message = text
    mock_msg.entities = entities
    mock_msg.reply_to = reply_to
    if media is None:
        mock_msg.media = None
    else:
        mock_msg.media = type(f"MessageMedia{media}", (), {})()
    mock_msg.action = None

    async def _fake_iter(*a, **kw):
        yield mock_msg

    mock_api = AsyncMock()
    mock_api.client.get_entity.return_value = mock_entity
    mock_api.client.iter_messages = _fake_iter
    mock_api.connect = AsyncMock()
    mock_api.disconnect = AsyncMock()

    with (
        patch("tg_export.cli.common.account_manager") as mock_mgr,
        patch("tg_export.api.TgApi", return_value=mock_api),
    ):
        mgr = MagicMock()
        mgr.resolve_account.return_value = "test"
        mgr.load_credentials.return_value = ("id", "hash")
        mgr.load_proxy.return_value = None
        mgr.session_path.return_value = "/tmp/test.session"
        mock_mgr.return_value = mgr

        runner = CliRunner()
        return runner.invoke(main, ["tg", "messages", "123", *args])


class TestTgMessagesOutput:
    def test_msg_id_in_output(self):
        """В выводе `tg messages` у каждого сообщения есть [msg_id]."""
        result = _invoke_tg_messages(["-n", "1"])

        assert "[42]" in result.output
        assert "Alice" in result.output
        assert "hello" in result.output

    def test_a_reply_is_marked_after_the_id(self):
        """В строке для терминала ответ отмечен номером исходного сообщения."""
        from telethon.tl.types import MessageReplyHeader

        result = _invoke_tg_messages(["-n", "1"], reply_to=MessageReplyHeader(reply_to_msg_id=40))

        assert "[42] ↪ 40  Alice: hello" in result.output
        assert "↪" not in _invoke_tg_messages(["-n", "1"]).output

    def test_text_truncated_to_200_chars_by_default(self):
        """Без опций текст обрезается до 200 знаков."""
        text = "x" * 250

        result = _invoke_tg_messages(["-n", "1"], text=text)

        assert "x" * 200 in result.output
        assert "x" * 201 not in result.output

    def test_no_truncate_prints_full_text(self):
        """--no-truncate печатает текст сообщения целиком."""
        text = "y" * 5000

        result = _invoke_tg_messages(["-n", "1", "--no-truncate"], text=text)

        assert text in result.output

    def test_truncate_sets_custom_length(self):
        """--truncate N обрезает текст до N знаков."""
        text = "z" * 100

        result = _invoke_tg_messages(["-n", "1", "--truncate", "10"], text=text)

        assert "z" * 10 in result.output
        assert "z" * 11 not in result.output

    def test_truncate_zero_prints_full_text(self):
        """--truncate 0 отключает обрезку."""
        text = "w" * 3000

        result = _invoke_tg_messages(["-n", "1", "--truncate", "0"], text=text)

        assert text in result.output

    def test_no_truncate_conflicts_with_truncate(self):
        """--no-truncate вместе с явным --truncate -- ошибка формы вызова."""
        result = _invoke_tg_messages(["-n", "1", "--no-truncate", "--truncate", "10"])

        assert result.exit_code == 2
        assert "--no-truncate" in result.output

    def test_negative_truncate_rejected(self):
        """Отрицательный --truncate -- ошибка формы вызова."""
        result = _invoke_tg_messages(["-n", "1", "--truncate", "-5"])

        assert result.exit_code == 2


class TestTgMessagesJson:
    """`--json` был у пяти запросных команд, а здесь вывод разбирался регулярным выражением.

    Текст сообщения может содержать переводы строк, поэтому построчный разбор
    формата `  <дата>  [<id>]  <отправитель>: <текст>` ломается на первом же
    многострочном сообщении.
    """

    def test_json_puts_an_array_of_messages_into_stdout_alone(self):
        import json

        result = _invoke_tg_messages(["-n", "1", "--json"])

        payload = json.loads(result.stdout)
        assert isinstance(payload, list) and len(payload) == 1, payload
        entry = payload[0]
        assert entry["id"] == 42
        assert entry["sender"] == "Alice"
        assert entry["text"] == "hello"
        assert entry["media"] is None
        assert entry["date"]

    def test_json_keeps_the_text_whole_by_default(self):
        """Обрезка нужна терминалу, а не разбирающей программе."""
        import json

        text = "x" * 250

        result = _invoke_tg_messages(["-n", "1", "--json"], text=text)

        assert json.loads(result.stdout)[0]["text"] == text

    def test_json_keeps_the_media_type_in_its_own_field(self):
        """В строке для терминала тип медиа приписан к тексту; разбирающей программе
        нужен сам текст и тип отдельно."""
        import json

        result = _invoke_tg_messages(["-n", "1", "--json"], media="Photo")

        entry = json.loads(result.stdout)[0]
        assert entry["media"] == "Photo"
        assert entry["text"] == "hello", entry

    def test_json_names_the_message_a_reply_answers(self):
        """Ответ связан с исходным сообщением полем `reply_to`, как в `tg watch`."""
        import json

        from telethon.tl.types import MessageReplyHeader

        plain = json.loads(_invoke_tg_messages(["-n", "1", "--json"]).stdout)[0]
        reply = json.loads(
            _invoke_tg_messages(["-n", "1", "--json"], reply_to=MessageReplyHeader(reply_to_msg_id=40)).stdout
        )[0]

        assert (plain["reply_to"], plain["reply_to_peer"]) == (None, None)
        assert (reply["reply_to"], reply["reply_to_peer"]) == (40, None)

    def test_json_lists_the_links_hidden_under_words(self):
        """Текст остаётся как отправлен, а адреса ссылок идут отдельным полем."""
        import json

        from telethon.tl.types import MessageEntityTextUrl

        entities = [MessageEntityTextUrl(offset=8, length=4, url="https://example.com")]
        result = _invoke_tg_messages(["-n", "1", "--json"], text="see the alfa", entities=entities)

        entry = json.loads(result.stdout)[0]
        assert entry["text"] == "see the alfa"
        assert entry["links"] == [{"offset": 8, "length": 4, "text": "alfa", "url": "https://example.com"}]

    def test_json_still_cuts_when_asked_to(self):
        import json

        result = _invoke_tg_messages(["-n", "1", "--json", "--truncate", "10"], text="z" * 100)

        assert json.loads(result.stdout)[0]["text"] == "z" * 10

    def test_json_cut_keeps_only_links_inside_the_cut_text(self):
        """Ссылка за границей обрезки не попадает в links: её смещения вышли бы за text."""
        import json

        from telethon.tl.types import MessageEntityTextUrl

        entities = [
            MessageEntityTextUrl(offset=0, length=4, url="https://example.com/a"),
            MessageEntityTextUrl(offset=14, length=4, url="https://example.com/b"),
        ]
        result = _invoke_tg_messages(
            ["-n", "1", "--json", "--truncate", "10"], text="alfa and then beta", entities=entities
        )

        entry = json.loads(result.stdout)[0]
        assert entry["text"] == "alfa and t"
        assert [link["url"] for link in entry["links"]] == ["https://example.com/a"]


class TestListingMatchesTheStream:
    def test_listing_line_and_stream_line_show_one_message_alike(self):
        """Строка `tg messages` и строка `tg watch` одного сообщения совпадают после даты и чата."""
        from telethon.tl.types import MessageEntityTextUrl, MessageReplyHeader

        from tg_export.watch import message_record, text_line

        entities = [MessageEntityTextUrl(offset=8, length=4, url="https://example.com")]
        reply = MessageReplyHeader(reply_to_msg_id=40)
        result = _invoke_tg_messages(
            ["-n", "1"], text="see the alfa", media="Photo", entities=entities, reply_to=reply
        )
        listing = next(line for line in result.stdout.splitlines() if "[42]" in line)

        message = SimpleNamespace(
            id=42,
            date=None,
            sender=SimpleNamespace(first_name="Alice", last_name=""),
            sender_id=None,
            message="see the alfa",
            entities=entities,
            reply_to=reply,
            media=type("MessageMediaPhoto", (), {})(),
            action=None,
            file=None,
            out=False,
        )
        stream = text_line(message_record(111, "Test Chat", message))

        tail = "[42] ↪ 40  Alice: [Photo] see the alfa (https://example.com)"
        assert listing.endswith(tail)
        assert stream.endswith(tail)


# ---------------------------------------------------------------------------
# TgApi: proxy / python-socks guard
# ---------------------------------------------------------------------------


def test_tgapi_raises_when_proxy_set_but_python_socks_missing(tmp_path):
    """Отказ входит в иерархию ошибок пакета: это состояние окружения, а не дефект.

    Голый `RuntimeError` печатался с приставкой «RuntimeError:» и советом
    перезапустить с `--debug`, тогда как соседние проверки прокси поднимают
    `ConfigError` и показывают одно сообщение по существу.
    """
    from tg_export.api import TgApi
    from tg_export.config import ConfigError

    proxy = ("socks5", "127.0.0.1", 1080, True, None, None)
    with (
        patch("tg_export.auth.importlib.util.find_spec", return_value=None),
        pytest.raises(ConfigError, match="python-socks"),
    ):
        TgApi(str(tmp_path / "test.session"), 1, "hash", proxy=proxy)


def test_the_missing_proxy_hint_names_a_dependency_of_the_package(tmp_path):
    """Подсказка должна называть то, что действительно вернёт пакет.

    Пока прокси-зависимость была отдельным набором, подсказка звала поставить
    его; теперь `python-socks` -- обычная зависимость, и та же команда ничего
    бы не поставила. Отсутствие пакета означает урезанное окружение, поэтому
    сообщение обязано называть сам пакет и способ восстановить окружение, а не
    набор, которого больше нет.
    """
    import tomllib

    from tg_export.api import TgApi
    from tg_export.config import ConfigError

    root = Path(__file__).resolve().parent.parent
    with (root / "pyproject.toml").open("rb") as fh:
        pyproject = tomllib.load(fh)
    required = "\n".join(pyproject["project"]["dependencies"])
    assert "python-socks" in required, "python-socks не в основных зависимостях -- подсказка о них лжёт"

    proxy = ("socks5", "127.0.0.1", 1080, True, None, None)
    with (
        patch("tg_export.auth.importlib.util.find_spec", return_value=None),
        pytest.raises(ConfigError) as excinfo,
    ):
        TgApi(str(tmp_path / "test.session"), 1, "hash", proxy=proxy)

    message = str(excinfo.value)
    assert "python-socks" in message, message
    assert "uv sync" in message, message
    assert "--extra proxy" not in message, "подсказка зовёт набор, который ничего не ставит"


def test_tgapi_passes_proxy_to_client_when_python_socks_available(tmp_path):
    from tg_export.api import TgApi

    proxy = ("socks5", "127.0.0.1", 1080, True, None, None)
    with (
        patch("tg_export.auth.importlib.util.find_spec", return_value=object()),
        patch("tg_export.api.FixedSQLiteSession"),
        patch("tg_export.api.TelegramClient") as mock_client,
    ):
        TgApi(str(tmp_path / "test.session"), 1, "hash", proxy=proxy)

    assert mock_client.call_args.kwargs["proxy"] == proxy


def test_tgapi_no_proxy_does_not_check_python_socks(tmp_path):
    from tg_export.api import TgApi

    with (
        patch("tg_export.auth.importlib.util.find_spec", return_value=None) as mock_find,
        patch("tg_export.api.FixedSQLiteSession"),
        patch("tg_export.api.TelegramClient") as mock_client,
    ):
        TgApi(str(tmp_path / "test.session"), 1, "hash", proxy=None)

    mock_find.assert_not_called()
    assert "proxy" not in mock_client.call_args.kwargs


# ---------------------------------------------------------------------------
# CLI: --version
# ---------------------------------------------------------------------------


def test_cli_version_option():
    from importlib.metadata import version

    from click.testing import CliRunner

    from tg_export.cli import main

    result = CliRunner().invoke(main, ["--version"])
    assert result.exit_code == 0
    assert version("tg-export") in result.output


# ---------------------------------------------------------------------------
# _tg_send: attachment mode and progress
# ---------------------------------------------------------------------------


class TestTgSend:
    @staticmethod
    def _run_send(tmp_path, file_count, as_document, text="caption"):
        from tg_export.cli.tg import _tg_send

        files = []
        for i in range(file_count):
            f = tmp_path / f"pic{i}.jpg"
            f.write_bytes(b"data" * (i + 1))
            files.append(str(f))

        api = AsyncMock()
        api.client = AsyncMock()

        @contextlib.asynccontextmanager
        async def fake_connected_api(_account_name):
            yield api, "acc"

        with (
            patch("tg_export.cli.common.connected_api", fake_connected_api),
            patch.object(cli_common, "_QUIET", True),
        ):
            asyncio.run(_tg_send("acc", [123], text, files, as_document))

        return api.client

    def test_single_file_sent_as_document_when_flag_set(self, tmp_path):
        send_file = self._run_send(tmp_path, 1, True).send_file

        assert send_file.await_count == 1
        assert send_file.await_args.kwargs["force_document"] is True

    def test_documents_are_sent_one_by_one(self, tmp_path):
        client = self._run_send(tmp_path, 3, True)
        send_file = client.send_file

        assert send_file.await_count == 3
        assert all(call.kwargs["force_document"] is True for call in send_file.await_args_list)
        # Каждый файл сперва загружается, и в сообщение уходит полученный
        # дескриптор, а не путь: части крупного файла отправляются
        # параллельно, чего send_file по пути не делает.
        assert client.upload_file.await_count == 3
        assert all(isinstance(call.args[0], str) for call in client.upload_file.await_args_list)

    def test_caption_goes_to_the_first_document_only(self, tmp_path):
        send_file = self._run_send(tmp_path, 3, True, text="hello").send_file
        captions = [call.kwargs["caption"] for call in send_file.await_args_list]

        assert captions == ["hello", "", ""]

    def test_photos_keep_album_grouping(self, tmp_path):
        send_file = self._run_send(tmp_path, 3, False).send_file

        assert send_file.await_count == 1
        assert send_file.await_args.kwargs["force_document"] is False
        assert len(send_file.await_args.args[1]) == 3

    def test_progress_callback_is_passed(self, tmp_path):
        upload_file = self._run_send(tmp_path, 2, True).upload_file

        # Прогресс считается по ходу загрузки частей, поэтому обратный вызов
        # уходит туда, а не в отправку готового сообщения.
        assert all(callable(call.kwargs["progress_callback"]) for call in upload_file.await_args_list)


@pytest.mark.asyncio
async def test_send_files_escapes_the_file_name_for_rich(tmp_path, monkeypatch):
    """Имя файла попадает в описание задачи rich, а rich разбирает его как
    разметку: `[draft]report.txt` печатается как report.txt -- квадратные скобки
    съедаются вместе с содержимым. В проекте для этого есть
    file_progress_description() с escape(), которой пользуется загрузчик
    экспорта.
    """
    import contextlib
    from unittest.mock import AsyncMock, MagicMock

    tricky = tmp_path / "[draft]report.txt"
    tricky.write_bytes(b"data")

    descriptions = []

    class _Progress:
        def add_task(self, description, **kwargs):
            descriptions.append(description)
            return len(descriptions)

        def update(self, *a, **k):
            pass

        def remove_task(self, *a, **k):
            pass

    @contextlib.contextmanager
    def fake_progress(by_bytes):
        yield _Progress()

    monkeypatch.setattr(cli_tg, "_upload_progress", fake_progress)

    client = MagicMock()
    client.send_file = AsyncMock()
    client.upload_file = AsyncMock(return_value="handle")

    await cli_tg._upload_files(client, [tricky], True)

    assert descriptions == ["\\[draft]report.txt"], descriptions


def test_rich_swallows_an_unescaped_file_name():
    """Проверка того, что экранирование действительно требуется: без него имя
    печатается искажённым, с ним -- дословно."""
    import io

    from rich.console import Console

    from tg_export.exporter import file_progress_description

    raw = io.StringIO()
    Console(file=raw, width=80, force_terminal=False).print("[draft]report.txt")
    assert raw.getvalue() == "report.txt\n"

    escaped = io.StringIO()
    Console(file=escaped, width=80, force_terminal=False).print(
        file_progress_description("[draft]report.txt")
    )
    assert escaped.getvalue() == "[draft]report.txt\n"


def test_upload_progress_is_silent_without_a_terminal(monkeypatch):
    """Экспортёр рисует живой прогресс только при `console.is_terminal`, а
    прогресс отправки такой проверки не имел: в конвейере и в файле журнала
    оседали перерисовки бара."""
    import tg_export.console as console_module

    fake_console = MagicMock()
    fake_console.is_terminal = False
    monkeypatch.setattr(console_module, "console", fake_console)

    with cli_tg._upload_progress(by_bytes=True) as progress:
        assert progress is None


def test_upload_progress_shows_percentage_in_both_modes(monkeypatch):
    """Итоговый вид бара не должен зависеть от режима: побайтовый показывал
    байты и скорость, альбомный -- проценты, и одна и та же команда выглядела
    по-разному в зависимости от числа файлов."""
    import io

    from rich.console import Console
    from rich.progress import TaskProgressColumn

    import tg_export.console as console_module

    monkeypatch.setattr(console_module, "console", Console(file=io.StringIO(), force_terminal=True))

    for by_bytes in (True, False):
        with cli_tg._upload_progress(by_bytes=by_bytes) as progress:
            assert progress is not None
            kinds = [type(c) for c in progress.columns]
            assert TaskProgressColumn in kinds, (by_bytes, kinds)


@pytest.mark.asyncio
async def test_album_progress_never_passes_the_file_count(tmp_path, monkeypatch):
    """Telethon режет альбом на группы по 10 и передаёт в колбэк остаток списка
    как total (25 -> 15 -> 5), тогда как sent считается от начала альбома.
    Колбэк перетирал этим значением свой total, и для более чем десяти файлов
    прогресс уходил за 100%."""
    import contextlib
    from unittest.mock import MagicMock

    files = []
    for i in range(25):
        f = tmp_path / f"f{i}.jpg"
        f.write_bytes(b"x")
        files.append(f)

    updates = []
    totals = {}

    class _Progress:
        def add_task(self, description, total=None, **kwargs):
            totals[1] = total
            return 1

        def update(self, task, completed=None, total=None, **kwargs):
            if total is not None:
                totals[task] = total
            if completed is not None:
                updates.append(completed)

        def remove_task(self, *a, **k):
            pass

    @contextlib.contextmanager
    def fake_progress(by_bytes):
        yield _Progress()

    monkeypatch.setattr(cli_tg, "_upload_progress", fake_progress)

    async def send_file(
        recipient,
        paths,
        caption=None,
        force_document=False,
        progress_callback=None,
        schedule=None,
        parse_mode=None,
    ):
        # Воспроизводит нарезку Telethon: sent -- сквозной, total -- остаток.
        assert progress_callback is not None
        sent_count = 0
        remaining = len(paths)
        while remaining:
            chunk = min(10, remaining)
            for i in range(1, chunk + 1):
                progress_callback(sent_count + i, remaining)
            sent_count += 10
            remaining -= chunk

    client = MagicMock()
    client.send_file = send_file

    uploads = await cli_tg._upload_files(client, files, False)
    assert uploads is None
    await cli_tg._send_files(client, 1, files, "text", False, uploads=uploads)

    assert totals[1] == 25, totals
    assert max(updates) <= 25, max(updates)


# ---------------------------------------------------------------------------
# tg info: разделение потоков и машиночитаемый вывод
# ---------------------------------------------------------------------------


def _invoke_tg_info(args: list[str], *, chat_ids=("123",), fail_on=(), calls: list | None = None):
    """Запустить `tg info` на подставном API; чаты из fail_on отвечают ошибкой.

    `calls` собирает аргументы каждого обращения к get_entity: по ним видно,
    разрешаются ли идентификаторы одним запросом или по одному.
    """
    from click.testing import CliRunner

    from tg_export.cli import main

    def one_entity(cid):
        if cid in fail_on:
            raise RuntimeError("chat unavailable")
        entity = MagicMock()
        entity.title = f"Chat {cid}"
        return entity

    def get_entity(cid):
        if calls is not None:
            calls.append(cid)
        if isinstance(cid, list):
            # Telethon разрешает список одним запросом, и отказ по любому из
            # идентификаторов завершает весь запрос ошибкой.
            return [one_entity(c) for c in cid]
        return one_entity(cid)

    history = MagicMock()
    history.count = 7
    history.messages = []

    mock_api = AsyncMock()
    mock_api.client.get_entity = AsyncMock(side_effect=get_entity)
    mock_api.client = AsyncMock(return_value=history, get_entity=AsyncMock(side_effect=get_entity))
    mock_api.connect = AsyncMock()
    mock_api.disconnect = AsyncMock()

    with (
        patch("tg_export.cli.common.account_manager") as mock_mgr,
        patch("tg_export.api.TgApi", return_value=mock_api),
    ):
        mgr = MagicMock()
        mgr.resolve_account.return_value = "test"
        mgr.load_credentials.return_value = ("id", "hash")
        mgr.load_proxy.return_value = None
        mgr.session_path.return_value = "/tmp/test.session"
        mock_mgr.return_value = mgr

        return CliRunner().invoke(main, ["tg", "info", *chat_ids, *args])


def test_tg_info_json_goes_to_stdout_alone():
    """Единственный способ получить машинный результат -- запись в файл; в пайп ничего.

    Остальные запросные команды (`account list`, `auth check`, `state show`)
    отдают JSON в stdout по флагу --json.
    """
    import json

    result = _invoke_tg_info(["--json"], chat_ids=("123", "456"))

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert [entry["id"] for entry in payload] == [123, 456]
    assert all(entry["messages"] == 7 for entry in payload)


def test_tg_info_keeps_the_counter_out_of_the_data_stream():
    """`tg info ... | grep` получал вперемешку данные и служебные строки."""
    result = _invoke_tg_info([], chat_ids=("123", "456"))

    assert result.exit_code == 0, result.stderr
    assert "[1/2]" not in result.stdout, result.stdout
    assert "Chat 123" in result.stdout
    assert "[1/2]" in result.stderr


def test_tg_info_without_any_chat_id_refuses_to_run():
    """Вызов, который не из чего собрать, -- отказ разобрать команду, а не успех.

    Ветка печатала подсказку и возвращала None, что вызывающий трактовал как
    нулевой код: под `--quiet` команда молчала и завершалась нулём, то есть
    скрипт не отличал её от успешной работы. Соседняя `tg send` на такую же
    ситуацию отвечает отказом.
    """
    result = _invoke_tg_info([], chat_ids=())

    assert result.exit_code == 2, f"код возврата {result.exit_code}, вывод: {result.stderr}"
    assert "Usage:" in result.stderr


def test_tg_info_prints_an_empty_document_when_the_filter_matched_nothing(tmp_path):
    """Фильтр, не подобравший ни одного чата, -- законный пустой результат.

    Под `--json` stdout оставался пустым: это не JSON-документ, и `jq` на нём
    падает с ошибкой разбора, хотя контракт `--json` обещает в stdout только
    документ.
    """
    import json

    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps([{"id": 1, "type": "personal"}]), encoding="utf-8")

    result = _invoke_tg_info(["--from-catalog", str(catalog), "--type", "channel", "--json"], chat_ids=())

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == []


def test_tg_info_reports_a_failed_chat_on_stderr():
    """Строка ERROR в stdout ломала машинную обработку вывода."""
    result = _invoke_tg_info([], chat_ids=("123", "456"), fail_on=(456,))

    assert result.exit_code == 1
    assert "ERROR" not in result.stdout
    assert "chat unavailable" in result.stderr


def test_upload_progress_yields_nothing_under_a_running_live(monkeypatch):
    """Рисует только верхний живой виджет console; остальные rich держит в стеке.

    Экспорт держит `Live` на общем console, прогресс отправки рисуется на нём
    же. Сегодня пути не пересекаются, но переиспользование `_send_files` внутри
    экспорта дало бы прогресс-бар, который стоит обновлений и ничего не
    показывает.
    """
    import io

    from rich.console import Console
    from rich.live import Live

    import tg_export.cli.tg as cli_tg
    import tg_export.console as console_module

    test_console = Console(file=io.StringIO(), force_terminal=True)
    monkeypatch.setattr(console_module, "console", test_console)

    with (
        Live(console=test_console, redirect_stdout=False, redirect_stderr=False),
        cli_tg._upload_progress(by_bytes=True) as progress,
    ):
        assert progress is None


def _preview_message(text=None, media=None, action=None, first="Ann", last="Lee", entities=None):
    msg = MagicMock()
    msg.message = text
    msg.entities = entities
    msg.media = media
    msg.action = action
    msg.sender = MagicMock(first_name=first, last_name=last)
    return msg


def test_the_preview_of_a_message_is_built_in_one_place():
    """Сборка пары (отправитель, текст) была скопирована в `messages` и в `info`.

    Копии разошлись: одна резала текст по `DEFAULT_MESSAGE_TEXT_LENGTH`, другая
    литералом 200, и правка настройки меняла вывод только одной команды.
    """
    from tg_export.cli.tg import _message_preview

    assert _message_preview(_preview_message("hello")) == ("Ann Lee", "hello")
    assert _message_preview(_preview_message(None, first="", last="")) == ("", "")

    photo = MagicMock()
    photo.__class__.__name__ = "MessageMediaPhoto"
    assert _message_preview(_preview_message("cat", media=photo))[1] == "[Photo] cat"
    assert _message_preview(_preview_message(None, media=photo))[1] == "[Photo]"

    created = MagicMock()
    created.__class__.__name__ = "MessageActionChatCreate"
    assert _message_preview(_preview_message("ignored", action=created))[1] == "(ChatCreate)"


def test_the_preview_shows_the_address_of_a_link_under_words():
    """Ссылка, привязанная к словам, печаталась одними словами, без адреса."""
    from telethon.tl.types import MessageEntityTextUrl

    from tg_export.cli.tg import _message_preview

    msg = _preview_message(
        "see the alfa", entities=[MessageEntityTextUrl(offset=8, length=4, url="https://example.com")]
    )

    assert _message_preview(msg)[1] == "see the alfa (https://example.com)"


def test_the_preview_is_cut_at_the_configured_length():
    """Длину задаёт настройка модуля, а не литерал в одной из команд."""
    from tg_export.cli.tg import _message_preview

    long_text = "x" * (cli_common.DEFAULT_MESSAGE_TEXT_LENGTH + 50)
    _, cut = _message_preview(_preview_message(long_text))

    assert len(cut) == cli_common.DEFAULT_MESSAGE_TEXT_LENGTH
    assert _message_preview(_preview_message(long_text), truncate=0)[1] == long_text


def test_tg_info_resolves_the_whole_catalog_in_one_request():
    """`--from-catalog --type` заведён ради пакетного опроса, а исполнялся поштучно.

    Идентификатора, которого нет в кеше сессии, `get_entity` стоит запроса к
    серверу: на каталоге в сотни чатов это столько же круговых задержек, идущих
    одна за другой.
    """
    calls: list = []

    result = _invoke_tg_info(["--json"], chat_ids=("123", "456", "789"), calls=calls)

    assert result.exit_code == 0, result.output
    assert calls == [[123, 456, 789]], f"идентификаторы разрешались по одному: {calls}"


def test_tg_info_still_reports_the_chat_that_failed_alone():
    """Пакетное разрешение падает целиком, поэтому остаётся поштучный проход.

    Отказ по одному чату не должен превращаться в отказ по всему каталогу.
    """
    calls: list = []

    result = _invoke_tg_info(["--json"], chat_ids=("123", "456"), fail_on=(456,), calls=calls)

    assert result.exit_code != 0, result.output
    assert '"id": 123' in result.output and '"error"' in result.output, result.output
    assert calls[0] == [123, 456], calls
    assert calls[1:] == [123, 456], f"после отказа пакета нужен поштучный проход: {calls}"


@pytest.mark.asyncio
async def test_download_compares_only_with_what_this_call_downloaded(monkeypatch, tmp_path):
    """Набор «уже скачанного» собирался из всего содержимого каталога.

    По умолчанию `--output .`, то есть текущий каталог, и в набор попадали
    посторонние файлы вместе с только что записанным `<msg_id>.txt`. Совпадение
    размера и первых 64 КБ приводило к тихому удалению скачанного медиа: вывод
    не содержал о нём ни строки.
    """
    import contextlib

    from tg_export.cli import common as cli_common
    from tg_export.cli import tg as cli_tg

    content = b"A" * 100
    (tmp_path / "unrelated.bin").write_bytes(content)

    api = MagicMock()
    api.client = _make_client(tmp_path, "media.bin", content)
    api.client.get_messages = AsyncMock(return_value=MagicMock(text=None, grouped_id=None))

    @contextlib.asynccontextmanager
    async def fake(_account_name):
        yield api, "me"

    monkeypatch.setattr(cli_common, "connected_api", fake)

    code = await cli_tg._tg_download("acc", 1, 2, tmp_path)

    assert code == 0
    assert (tmp_path / "media.bin").exists(), "скачанный файл удалён из-за постороннего файла каталога"


def test_the_message_text_can_be_given_without_the_command_line(tmp_path, monkeypatch):
    """Текст сообщения проходил только через argv, видимый в `ps` и истории оболочки.

    Проект уже считает этот канал своим: у `--api-hash` стоит скрытый ввод, а
    справка предупреждает про историю оболочки. Текст сообщения -- данные того
    же класса, ради которых каталог выгрузки создаётся доступным только
    владельцу.
    """
    from click.testing import CliRunner

    from tg_export.cli import tg as tg_cli

    sent: list[str | None] = []

    async def fake_send(
        account, parsed, text, files, as_document, mime_type=None, schedule=None, parse_mode=None
    ):
        sent.append(text)
        return 0

    monkeypatch.setattr(tg_cli, "_tg_send", fake_send)

    text_file = tmp_path / "message.txt"
    text_file.write_text("секрет", encoding="utf-8")

    result = CliRunner().invoke(tg_cli.tg_send, ["--text-file", str(text_file), "42"])
    assert result.exit_code == 0, result.output

    result = CliRunner().invoke(tg_cli.tg_send, ["--text-file", "-", "42"], input="со входа")
    assert result.exit_code == 0, result.output

    assert sent == ["секрет", "со входа"]


def test_the_text_option_says_it_goes_through_the_command_line():
    """Предупреждение стоит там же, где у `--api-hash`: в справке самой опции."""
    import click

    from tg_export.cli.tg import tg_send

    option = next(param for param in tg_send.params if param.name == "text")
    assert isinstance(option, click.Option)

    assert "command line" in (option.help or "").lower()


def test_a_type_filter_without_a_catalog_is_a_refusal_to_parse_the_call():
    """`--type` отбирает чаты каталога, и без каталога отбирать нечего.

    Справка опции говорит «(with --from-catalog)», но вызов с
    идентификаторами и `--type` принимался: команда опрашивала все
    перечисленные чаты, как если бы отбора не просили, и ничем об этом не
    сообщала.
    """
    from click.testing import CliRunner

    from tg_export.cli import main

    result = CliRunner().invoke(main, ["tg", "info", "123", "--type", "personal"])

    assert result.exit_code == 2, result.output
    assert "--from-catalog" in result.output


def test_two_ways_to_ask_for_a_format_at_once_are_a_refusal_to_parse_the_call():
    """`--json` -- краткая форма `--format json`, а `--format yaml --json` требует обе.

    Побеждал `--json`, и YAML пользователь не получал -- без единого признака
    того, что его `--format` отброшен.
    """
    from click.testing import CliRunner

    from tg_export.cli import main

    result = CliRunner().invoke(main, ["list", "--format", "yaml", "--json"])

    assert result.exit_code == 2, result.output
    assert "--format" in result.output


@pytest.mark.asyncio
async def test_tg_download_reports_what_it_saved_as_a_document(tmp_path, monkeypatch, capsys):
    """Единственный результат команды -- пути, и прочитать их программой было нельзя.

    Все три строки шли в поток диагностики, причём как неessential: под
    `--quiet` они исчезали совсем, а stdout оставался пустым всегда. Имена
    файлов выбирает Telethon, поэтому узнать, что именно скачано, можно было
    только разбором прозы или повторным просмотром каталога.
    """
    import contextlib
    import json as json_mod

    from tg_export.cli import common as cli_common
    from tg_export.cli import tg as cli_tg

    content = b"B" * 10
    api = MagicMock()
    api.client = _make_client(tmp_path, "media.bin", content)
    api.client.get_messages = AsyncMock(return_value=MagicMock(text="hi", grouped_id=None))

    @contextlib.asynccontextmanager
    async def fake(_account_name):
        yield api, "me"

    monkeypatch.setattr(cli_common, "connected_api", fake)

    code = await cli_tg._tg_download("acc", 1, 2, tmp_path, as_json=True)

    assert code == 0
    document = json_mod.loads(capsys.readouterr().out)
    assert document["chat_id"] == 1
    assert document["msg_id"] == 2
    assert document["text_file"].endswith("2.txt")
    assert [Path(p).name for p in document["media"]] == ["media.bin"]


class TestTerminalOutputIsNotControlledByTelegram:
    def test_escape_sequences_of_a_message_do_not_reach_the_terminal(self):
        """Текст сообщения задаёт Telegram, а терминал исполняет escape-последовательности.

        То же правило уже применялось к именам на пути к файловой системе, но
        не к строкам, которые печатает `tg messages`.
        """
        text = "\x1b[2Kстёртая\x9b2K строка\x07"

        result = _invoke_tg_messages(["-n", "1"], text=text)

        assert "\x1b" not in result.output
        assert "\x9b" not in result.output  # однобайтовый CSI из набора C1
        assert "\x07" not in result.output
        assert "стёртая2K строка" in result.output

    @pytest.mark.parametrize("extra", [[], ["--truncate", "40"]])
    def test_line_breaks_of_a_message_stay_visible(self, extra):
        """Строки сообщения не склеиваются: перенос показан маркером, табуляция -- пробелом."""
        result = _invoke_tg_messages(["-n", "1", *extra], text="первая\r\nвторая\nтретья\tчетвёртая")

        assert "первая ↵ вторая ↵ третья четвёртая" in result.output
        assert result.output.count("\n") == 3  # заголовок, пустая строка, одна строка сообщения

    def test_a_negative_limit_is_refused(self):
        """`-n -5` уходил в Telethon как предел выборки."""
        result = _invoke_tg_messages(["-n", "-5"])

        assert result.exit_code == 2, result.output


def test_tg_info_with_output_file_says_which_chat_failed(tmp_path):
    """Команда завершалась кодом 1, не сказав об отказе ни слова.

    Строка об ошибке печаталась только при отсутствии `--output-file`, а под
    `--quiet` вывода не было вовсе: оставался код возврата без причины.
    """
    out = tmp_path / "info.json"

    result = _invoke_tg_info(["--output-file", str(out)], chat_ids=("123", "456"), fail_on=(456,))

    assert result.exit_code == 1, result.output
    assert "ERROR" in result.output, result.output
    assert "chat unavailable" in result.output


def test_tg_info_counts_the_failed_chats_apart_from_the_saved_ones(tmp_path):
    """«Saved 2 entries» считало и запись об отказе."""
    out = tmp_path / "info.json"

    result = _invoke_tg_info(["--output-file", str(out)], chat_ids=("123", "456"), fail_on=(456,))

    assert "1 of them failed" in result.output, result.output


def test_tg_download_json_puts_a_document_on_stdout(tmp_path):
    """Единственная запросная команда, чей `--json` не проверялся ни разу."""
    import json as json_mod

    from click.testing import CliRunner

    from tg_export.cli import main

    message = MagicMock()
    message.text = "привет"
    message.media = None
    message.grouped_id = None

    mock_api = AsyncMock()
    mock_api.client.get_messages = AsyncMock(return_value=message)
    mock_api.connect = AsyncMock()
    mock_api.disconnect = AsyncMock()

    with (
        patch("tg_export.cli.common.account_manager") as mock_mgr,
        patch("tg_export.api.TgApi", return_value=mock_api),
    ):
        mgr = MagicMock()
        mgr.resolve_account.return_value = "test"
        mgr.load_credentials.return_value = ("id", "hash")
        mgr.load_proxy.return_value = None
        mgr.session_path.return_value = "/tmp/test.session"
        mock_mgr.return_value = mgr

        result = CliRunner().invoke(
            main, ["tg", "download", "123", "42", "--output", str(tmp_path), "--json"]
        )

    assert result.exit_code == 0, result.output
    payload = json_mod.loads(result.stdout)
    assert payload["chat_id"] == 123 and payload["msg_id"] == 42, payload
    assert payload["text_file"] is not None, payload
    assert Path(payload["text_file"]).read_text(encoding="utf-8") == "привет"


@pytest.fixture
def upload_client(monkeypatch):
    """Подставной клиент для выгрузки и отправки файлов, без полос прогресса."""
    import contextlib
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr(cli_tg, "_upload_progress", lambda by_bytes: contextlib.nullcontext())
    client = MagicMock()
    client.send_file = AsyncMock()
    client.upload_file = AsyncMock(return_value="handle")
    return client


@pytest.mark.asyncio
async def test_send_files_declares_the_given_mime_type(tmp_path, upload_client):
    """Заданный тип уходит в сообщение вместо угаданного по имени. Telegram на
    Android открывает файл с неизвестным системе расширением по типу из
    сообщения, поэтому `.nodepick` с собственным типом открывается сразу в
    nodepick, а угаданный `application/octet-stream` даёт выбор приложения.
    Две картинки без --as-document иначе ушли бы альбомом, где тип не задаётся.
    """
    files = [tmp_path / "a.nodepick", tmp_path / "b.nodepick"]
    for f in files:
        f.write_text("{}")
    client = upload_client

    uploads = await cli_tg._upload_files(client, files, False, mime_type="application/vnd.nodepick+json")
    await cli_tg._send_files(client, 1, files, "text", False, uploads=uploads)

    declared = [call.kwargs.get("mime_type") for call in client.send_file.await_args_list]
    assert declared == ["application/vnd.nodepick+json"] * 2, declared


@pytest.mark.asyncio
async def test_send_files_guesses_the_mime_type_without_one(tmp_path, upload_client):
    """Без --mime-type тип по-прежнему угадывается по имени."""
    doc = tmp_path / "notes.txt"
    doc.write_text("x")
    client = upload_client

    uploads = await cli_tg._upload_files(client, [doc], True)
    await cli_tg._send_files(client, 1, [doc], "text", True, uploads=uploads)

    assert client.send_file.await_args.kwargs.get("mime_type") == "text/plain"


# ---------------------------------------------------------------------------
# _tg_send: однократная выгрузка и проверка момента перед отправкой
# ---------------------------------------------------------------------------


class TestUploadOnceAndCheckBeforeSend:
    """Файлы выгружаются один раз до цикла по получателям, а момент `--schedule`
    проверяется непосредственно перед каждым `send_file`, а не до выгрузки."""

    @staticmethod
    def _files(tmp_path, names):
        paths = []
        for name in names:
            f = tmp_path / name
            f.write_bytes(b"data")
            paths.append(str(f))
        return paths

    @staticmethod
    def _run(client, recipients, files, *, as_document=False, mime_type=None, schedule=None):
        api = MagicMock()
        api.client = client

        @contextlib.asynccontextmanager
        async def connected(_account):
            yield api, "acc"

        with (
            patch("tg_export.cli.common.connected_api", connected),
            patch.object(cli_common, "_QUIET", True),
        ):
            return asyncio.run(
                cli_tg._tg_send(
                    "acc", recipients, "подпись", files, as_document, mime_type=mime_type, schedule=schedule
                )
            )

    def test_moment_passed_during_upload_is_refused_without_sending(self, tmp_path, monkeypatch):
        """Выгрузка длится минуту, а до момента оставалось 30 с: сообщение не
        отправляется вовсе -- ни сразу, ни с прошедшим моментом."""
        from datetime import datetime, timedelta

        now = [datetime(2030, 1, 1, 12, 0).astimezone()]
        monkeypatch.setattr(cli_tg, "local_now", lambda: now[0])

        async def slow_upload(client, path, *, progress_callback=None):
            now[0] += timedelta(minutes=1)
            return "handle"

        monkeypatch.setattr("tg_export.upload.upload_file", slow_upload)
        client = MagicMock()
        client.send_file = AsyncMock()

        code = self._run(
            client,
            [101],
            self._files(tmp_path, ["report.bin"]),
            as_document=True,
            schedule=now[0] + timedelta(seconds=30),
        )

        assert code == 1
        client.send_file.assert_not_awaited()

    def test_files_are_uploaded_once_for_all_recipients(self, tmp_path, monkeypatch):
        """Два получателя -- одна выгрузка; обоим уходит один и тот же дескриптор."""
        upload = AsyncMock(return_value="handle")
        monkeypatch.setattr("tg_export.upload.upload_file", upload)
        client = MagicMock()
        client.send_file = AsyncMock()

        code = self._run(client, [101, 202], self._files(tmp_path, ["report.bin"]), as_document=True)

        assert code == 0
        assert upload.await_count == 1
        calls = client.send_file.await_args_list
        assert [c.args for c in calls] == [(101, "handle"), (202, "handle")]

    def test_every_document_is_uploaded_once(self, tmp_path, monkeypatch):
        """Несколько документов на несколько получателей: каждый файл выгружается
        один раз, подпись по-прежнему только у первого файла каждого получателя."""
        upload = AsyncMock(side_effect=lambda client, path, **kw: f"h-{path.name}")
        monkeypatch.setattr("tg_export.upload.upload_file", upload)
        client = MagicMock()
        client.send_file = AsyncMock()

        code = self._run(client, [101, 202], self._files(tmp_path, ["a.bin", "b.bin"]), as_document=True)

        assert code == 0
        assert upload.await_count == 2
        calls = client.send_file.await_args_list
        assert [(c.args, c.kwargs["caption"]) for c in calls] == [
            ((101, "h-a.bin"), "подпись"),
            ((101, "h-b.bin"), ""),
            ((202, "h-a.bin"), "подпись"),
            ((202, "h-b.bin"), ""),
        ]

    def test_declared_mime_type_reaches_every_recipient(self, tmp_path, monkeypatch):
        """Тип, вычисленный при выгрузке, уходит в сообщение каждому получателю."""
        monkeypatch.setattr("tg_export.upload.upload_file", AsyncMock(return_value="handle"))
        client = MagicMock()
        client.send_file = AsyncMock()

        self._run(client, [101, 202], self._files(tmp_path, ["a.dat"]), mime_type="application/x-sample")

        declared = [c.kwargs["mime_type"] for c in client.send_file.await_args_list]
        assert declared == ["application/x-sample"] * 2

    def test_moment_is_checked_before_each_file_of_a_recipient(self, tmp_path, monkeypatch):
        """Момент, ставший слишком близким после первого документа, не даёт
        отправить второй с тем же моментом."""
        from datetime import datetime, timedelta

        now = [datetime(2030, 1, 1, 12, 0).astimezone()]
        monkeypatch.setattr(cli_tg, "local_now", lambda: now[0])
        monkeypatch.setattr("tg_export.upload.upload_file", AsyncMock(return_value="handle"))

        async def send_file(*args, **kwargs):
            now[0] += timedelta(minutes=1)

        client = MagicMock()
        client.send_file = AsyncMock(side_effect=send_file)

        code = self._run(
            client,
            [101],
            self._files(tmp_path, ["a.bin", "b.bin"]),
            as_document=True,
            schedule=now[0] + timedelta(seconds=30),
        )

        assert code == 1
        assert client.send_file.await_count == 1

    def test_album_moment_is_checked_right_before_its_send(self, tmp_path, monkeypatch):
        """Альбом выгружается внутри send_file, поэтому момент проверяется прямо
        перед ним: после долгого альбома первому получателю второй не получает
        сообщение с моментом, который уже прошёл."""
        from datetime import datetime, timedelta

        now = [datetime(2030, 1, 1, 12, 0).astimezone()]
        monkeypatch.setattr(cli_tg, "local_now", lambda: now[0])

        async def send_file(*args, **kwargs):
            now[0] += timedelta(minutes=1)

        client = MagicMock()
        client.send_file = AsyncMock(side_effect=send_file)

        code = self._run(
            client,
            [101, 202],
            self._files(tmp_path, ["a.jpg", "b.jpg"]),
            schedule=now[0] + timedelta(seconds=30),
        )

        assert code == 1
        assert [c.args[0] for c in client.send_file.await_args_list] == [101]

    def test_failed_upload_fails_every_recipient_without_sending(self, tmp_path, monkeypatch, capsys):
        """Если выгрузка не удалась, не отправляется никому, а итог называет всех
        получателей неудачными."""
        monkeypatch.setattr("tg_export.upload.upload_file", AsyncMock(side_effect=RuntimeError("boom")))
        client = MagicMock()
        client.send_file = AsyncMock()

        code = self._run(client, [101, 202], self._files(tmp_path, ["a.bin"]), as_document=True)

        assert code == 1
        client.send_file.assert_not_awaited()
        err = capsys.readouterr().err
        assert "boom" in err
        assert "Delivered to 0/2" in err


@pytest.fixture
def callback_chat(monkeypatch):
    from telethon.tl import types
    from telethon.tl.types.messages import BotCallbackAnswer

    def button(data=b"\xff\x00", text="Continue", requires_password=None):
        if hasattr(types, "InlineButtonTypeCallback"):
            return types.KeyboardInlineButton(text, types.InlineButtonTypeCallback(data, requires_password))
        return vars(types)["KeyboardButtonCallback"](text, data, requires_password)

    row_type = vars(types).get("KeyboardInlineButtonRow", types.KeyboardButtonRow)
    bot = types.User(id=17, bot=True, first_name="Example")
    peer = types.InputPeerUser(17, 100)
    markup = types.ReplyInlineMarkup([row_type(buttons=[button(), button(requires_password=True)])])
    msg = SimpleNamespace(id=42, reply_markup=markup, chat_id=17, sender_id=17)

    async def iter_messages(*args, **kwargs):
        yield msg

    client = AsyncMock(return_value=BotCallbackAnswer(cache_time=0, message="Accepted", alert=True))
    client.get_entity.return_value = bot
    client.get_input_entity.return_value = peer
    client.get_messages.return_value = [msg]
    client.iter_messages = iter_messages
    connection_options = []

    @contextlib.asynccontextmanager
    async def connected_api(account, **kwargs):
        connection_options.append((account, kwargs))
        yield SimpleNamespace(client=client), account

    monkeypatch.setattr(cli_common, "connected_api", connected_api)
    return SimpleNamespace(
        client=client, bot=bot, peer=peer, msg=msg, button=button, options=connection_options
    )


def _read_callback_button(runner):
    import json

    result = runner.invoke(cli_tg.tg, ["messages", "@examplebot", "--json", "--account", "test"])
    assert result.exit_code == 0, result.exception
    message = json.loads(result.stdout)[0]
    assert message["id"] == 42
    button, password_button = message["inline_buttons"][0]
    assert "fingerprint" not in password_button
    assert (button["row"], button["column"], button["type"], button["text"]) == (1, 1, "callback", "Continue")
    assert set(button) == {"row", "column", "type", "text", "fingerprint"}
    return button


def _invoke_click(runner, fingerprint):
    return runner.invoke(
        cli_tg.tg,
        [
            "click",
            "@examplebot",
            "42",
            "--row",
            "1",
            "--column",
            "1",
            "--fingerprint",
            fingerprint,
            "--account",
            "test",
        ],
    )


def test_callback_uses_the_current_binary_button_data_once(callback_chat):
    import json

    from click.testing import CliRunner
    from telethon.tl.functions.messages import GetBotCallbackAnswerRequest

    runner = CliRunner()
    button = _read_callback_button(runner)
    result = _invoke_click(runner, button["fingerprint"])

    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout) == {"message": "Accepted", "alert": True, "url": None}
    assert callback_chat.options == [("test", {}), ("test", {"no_retries": True})]
    callback_chat.client.get_messages.assert_awaited_once_with(callback_chat.peer, ids=42)
    callback_chat.client.assert_awaited_once()
    request = callback_chat.client.await_args.args[0]
    assert isinstance(request, GetBotCallbackAnswerRequest)
    assert (request.msg_id, request.peer, request.data) == (42, callback_chat.peer, b"\xff\x00")


@pytest.mark.parametrize(
    "change",
    [
        "payload",
        "label",
        "password",
        "markup",
        "id",
        "missing",
        "sender",
        "chat",
        "non-bot",
        "via-bot",
        "forward",
        "outgoing",
    ],
)
def test_callback_refuses_a_changed_button_or_target(callback_chat, change):
    from click.testing import CliRunner

    runner = CliRunner()
    button = _read_callback_button(runner)
    msg = callback_chat.msg
    if change == "payload":
        msg.reply_markup.rows[0].buttons[0] = callback_chat.button(data=b"changed")
    elif change == "label":
        msg.reply_markup.rows[0].buttons[0] = callback_chat.button(text="Different action")
    elif change == "password":
        msg.reply_markup.rows[0].buttons[0] = callback_chat.button(requires_password=True)
    elif change == "markup":
        msg.reply_markup = None
    elif change == "id":
        msg.id = 43
    elif change == "missing":
        callback_chat.client.get_messages.return_value = []
    elif change == "sender":
        msg.sender_id = 18
    elif change == "chat":
        msg.chat_id = 18
    elif change == "non-bot":
        callback_chat.bot.bot = False
    elif change == "via-bot":
        msg.via_bot_id = 18
    elif change == "forward":
        msg.fwd_from = object()
    elif change == "outgoing":
        msg.out = True

    result = _invoke_click(runner, button["fingerprint"])

    from tg_export.errors import TgExportError

    assert isinstance(result.exception, TgExportError)
    callback_chat.client.assert_not_awaited()


def test_callback_timeout_does_not_repeat_the_request(callback_chat):
    from click.testing import CliRunner

    runner = CliRunner()
    button = _read_callback_button(runner)
    callback_chat.client.side_effect = TimeoutError()

    result = _invoke_click(runner, button["fingerprint"])

    assert result.exit_code != 0
    assert "Check the bot chat before trying again" in str(result.exception)
    callback_chat.client.assert_awaited_once()


def test_callback_rejects_bad_fingerprint_before_connecting(callback_chat):
    from click.testing import CliRunner

    result = _invoke_click(CliRunner(), "invalid")

    assert result.exit_code == 2
    assert callback_chat.options == []


def test_callback_connection_disables_telethon_retries(tmp_path, monkeypatch):
    from tg_export.api import TgApi

    client_factory = MagicMock()
    client_factory.return_value.disconnect = AsyncMock()
    monkeypatch.setattr("tg_export.api.TelegramClient", client_factory)
    api = TgApi(tmp_path / "test.session", 1, "hash", no_retries=True)
    try:
        assert client_factory.call_args.kwargs == {
            "request_retries": 0,
            "flood_sleep_threshold": 0,
            "auto_reconnect": False,
            "raise_last_call_error": True,
        }
    finally:
        asyncio.run(api.disconnect())
