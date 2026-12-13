import asyncio
from pathlib import Path

import pytest

from tg_export.config import MediaConfig
from tg_export.media import check_disk_space, check_skip_reason, media_subdir
from tg_export.models import DocumentMedia, FileInfo, MediaType, PhotoMedia


def test_check_skip_allowed_type():
    media = PhotoMedia(
        type=MediaType.photo,
        file=FileInfo(id=1, size=1000, name="photo.jpg", mime_type="image/jpeg", local_path=None),
        width=100,
        height=100,
    )
    cfg = MediaConfig(types=["photo", "video"], max_file_size_bytes=50 * 1024**2, concurrent_downloads=3)
    assert check_skip_reason(media, cfg) is None


def test_check_skip_disallowed_type():
    media = PhotoMedia(
        type=MediaType.photo,
        file=FileInfo(id=1, size=1000, name="photo.jpg", mime_type="image/jpeg", local_path=None),
        width=100,
        height=100,
    )
    cfg = MediaConfig(types=["document"], max_file_size_bytes=50 * 1024**2, concurrent_downloads=3)
    assert check_skip_reason(media, cfg) == "skipped_by_type"


def test_check_skip_file_too_large():
    media = DocumentMedia(
        type=MediaType.document,
        file=FileInfo(id=1, size=100 * 1024**2, name="big.zip", mime_type="application/zip", local_path=None),
        name="big.zip",
        mime_type="application/zip",
    )
    cfg = MediaConfig(types=["document"], max_file_size_bytes=50 * 1024**2, concurrent_downloads=3)
    assert check_skip_reason(media, cfg) == "skipped_by_size"


def test_check_skip_all_types():
    media = PhotoMedia(
        type=MediaType.photo,
        file=FileInfo(id=1, size=1000, name="p.jpg", mime_type="image/jpeg", local_path=None),
        width=100,
        height=100,
    )
    cfg = MediaConfig(types=["all"], max_file_size_bytes=50 * 1024**2, concurrent_downloads=3)
    assert check_skip_reason(media, cfg) is None


def test_media_subdir():
    assert media_subdir(MediaType.photo) == "photos"
    assert media_subdir(MediaType.video) == "videos"
    assert media_subdir(MediaType.document) == "files"
    assert media_subdir(MediaType.voice) == "voice_messages"
    assert media_subdir(MediaType.video_note) == "video_messages"
    assert media_subdir(MediaType.sticker) == "stickers"
    assert media_subdir(MediaType.gif) == "gifs"


def test_check_disk_space():
    assert check_disk_space(Path("/tmp"), min_free_bytes=1) is True
    assert check_disk_space(Path("/tmp"), min_free_bytes=10**18) is False


def _downloader(api, tmp_path):
    """MediaDownloader на подставных api и состоянии."""
    from unittest.mock import AsyncMock, MagicMock

    from tg_export.media import MediaDownloader

    state = MagicMock()
    state.get_file = AsyncMock(return_value=None)
    state.register_file = AsyncMock()
    state.find_file_by_id = AsyncMock(return_value=None)
    state.get_file_any_chat = AsyncMock(return_value=None)
    cfg = MediaConfig(types=["all"], max_file_size_bytes=50 * 1024**2, concurrent_downloads=3)
    dl = MediaDownloader(api, state, cfg, min_free_bytes=0)
    return dl


def _photo(file_id=1, name="photo.jpg", size=4):
    return PhotoMedia(
        type=MediaType.photo,
        file=FileInfo(id=file_id, size=size, name=name, mime_type="image/jpeg", local_path=None),
        width=1,
        height=1,
    )


@pytest.mark.asyncio
async def test_failed_download_keeps_the_files_of_other_downloads(tmp_path, monkeypatch):
    """Уборка после отказа удаляла всё новое в общем каталоге чата, а снимок
    каталога снимался ещё до захвата семафора. С параллельными загрузками это
    означает удаление файлов, которые в это же время дописал сосед.
    """
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr("tg_export.media._MAX_DOWNLOAD_ATTEMPTS", 1)

    chat_dir = tmp_path / "chat"
    neighbour = chat_dir / "photos" / "neighbour.jpg"

    async def download_media(tl_message, target_dir, progress_cb=None):
        # Пока идёт эта загрузка, соседняя завершает свою и кладёт файл рядом.
        neighbour.parent.mkdir(parents=True, exist_ok=True)
        neighbour.write_bytes(b"kept")
        raise OSError("connection dropped")

    api = MagicMock()
    api.download_media = AsyncMock(side_effect=download_media)
    dl = _downloader(api, tmp_path)

    msg = MagicMock()
    msg.id = 10
    msg.file = None

    with pytest.raises(OSError):
        await dl.download(msg, _photo(), chat_dir, chat_id=1)

    assert neighbour.exists(), "уборка после отказа снесла файл соседней загрузки"


@pytest.mark.asyncio
async def test_failed_download_leaves_no_partial_of_its_own(tmp_path, monkeypatch):
    """Свой недокачанный файл после отказа остаться не должен."""
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr("tg_export.media._MAX_DOWNLOAD_ATTEMPTS", 1)

    chat_dir = tmp_path / "chat"

    async def download_media(tl_message, target_dir, progress_cb=None):
        (Path(target_dir) / "partial.jpg").write_bytes(b"half")
        raise OSError("connection dropped")

    api = MagicMock()
    api.download_media = AsyncMock(side_effect=download_media)
    dl = _downloader(api, tmp_path)

    msg = MagicMock()
    msg.id = 11
    msg.file = None

    with pytest.raises(OSError):
        await dl.download(msg, _photo(), chat_dir, chat_id=1)

    leftovers = list((chat_dir / "photos").rglob("*"))
    assert leftovers == [], leftovers


@pytest.mark.asyncio
async def test_successful_download_does_not_overwrite_a_different_file(tmp_path):
    """Совпадение имён не должно затирать чужой файл: до правки Telethon сам
    подбирал свободное имя, потому что видел целевой каталог."""
    from unittest.mock import AsyncMock, MagicMock

    chat_dir = tmp_path / "chat"
    photos = chat_dir / "photos"
    photos.mkdir(parents=True)
    (photos / "photo.jpg").write_bytes(b"older")

    async def download_media(tl_message, target_dir, progress_cb=None):
        path = Path(target_dir) / "photo.jpg"
        path.write_bytes(b"newer")
        return str(path)

    api = MagicMock()
    api.download_media = AsyncMock(side_effect=download_media)
    dl = _downloader(api, tmp_path)

    msg = MagicMock()
    msg.id = 12
    msg.file = None

    path, status = await dl.download(msg, _photo(), chat_dir, chat_id=1)

    assert status == "downloaded"
    assert (photos / "photo.jpg").read_bytes() == b"older"
    assert path is not None and Path(path).read_bytes() == b"newer"


@pytest.mark.asyncio
async def test_each_retry_leaves_a_trace_in_the_log(tmp_path, monkeypatch, caplog):
    """Бесшумные повторы неотличимы от зависшего процесса.

    Наружу доходило только исключение последней попытки, а причина предыдущих
    и величина задержки терялись целиком.
    """
    import logging
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr("tg_export.media._MAX_DOWNLOAD_ATTEMPTS", 3)
    monkeypatch.setattr("tg_export.media.asyncio.sleep", AsyncMock())

    api = MagicMock()
    api.download_media = AsyncMock(side_effect=ConnectionResetError("connection dropped"))
    dl = _downloader(api, tmp_path)

    msg = MagicMock()
    msg.id = 77
    msg.file = None

    with caplog.at_level(logging.DEBUG, logger="tg_export.media"), pytest.raises(ConnectionResetError):
        await dl.download(msg, _photo(), tmp_path / "chat", chat_id=5)

    attempts = [r for r in caplog.records if "attempt" in r.getMessage() and r.levelno == logging.DEBUG]
    assert len(attempts) == 2, f"нет записей о неудачных попытках: {[r.getMessage() for r in caplog.records]}"
    assert any("ConnectionResetError" in r.getMessage() for r in attempts)
    assert any(r.levelno == logging.WARNING and "77" in r.getMessage() for r in caplog.records), (
        "исчерпание попыток не поднято до WARNING"
    )


@pytest.mark.asyncio
async def test_a_telegram_server_error_is_retried_like_a_network_one(tmp_path, monkeypatch):
    """Отказы Telegram RPC -- те же временные сбои, что и обрыв сокета.

    Они наследуются от RPCError, а не от OSError, и потому не ретраились вовсе:
    один ServerError обрывал файл, хотя повтор дал бы результат.
    """
    from unittest.mock import AsyncMock, MagicMock

    from telethon.errors import ServerError

    monkeypatch.setattr("tg_export.media.asyncio.sleep", AsyncMock())

    calls = []

    async def download_media(tl_message, target_dir, progress_cb=None):
        calls.append(1)
        if len(calls) == 1:
            raise ServerError(request=None, message="INTERNAL")
        path = Path(target_dir) / "photo.jpg"
        path.write_bytes(b"data")
        return str(path)

    api = MagicMock()
    api.download_media = AsyncMock(side_effect=download_media)
    dl = _downloader(api, tmp_path)

    msg = MagicMock()
    msg.id = 78
    msg.file = None

    local_path, status = await dl.download(msg, _photo(), tmp_path / "chat", chat_id=5)

    assert status == "downloaded", f"ServerError не был повторён: {status}"
    assert len(calls) == 2
    assert local_path is not None and local_path.exists()


@pytest.mark.asyncio
async def test_reuse_replaces_a_truncated_leftover_instead_of_returning_it(tmp_path):
    """Совпадения имени недостаточно: обрыв прошлого прогона оставляет файл
    того же имени и меньшего размера, а путь переиспользования возвращал его
    как готовый и регистрировал в состоянии со статусом done.
    """
    from unittest.mock import AsyncMock, MagicMock

    src = tmp_path / "other_chat" / "photos" / "photo.jpg"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"full")

    chat_dir = tmp_path / "chat"
    dst = chat_dir / "photos" / "photo.jpg"
    dst.parent.mkdir(parents=True)
    dst.write_bytes(b"tr")

    dl = _downloader(MagicMock(), tmp_path)
    dl.state.get_file_any_chat = AsyncMock(return_value={"chat_id": 2, "local_path": str(src)})

    result = await dl._try_link_intra_account(_photo(), chat_dir, chat_id=1)

    assert result == dst
    assert dst.read_bytes() == b"full"


@pytest.mark.asyncio
async def test_a_failed_handover_is_not_reported_as_a_reused_file(tmp_path, monkeypatch):
    """Отказ переноса -- это не «файл на месте».

    Ни ссылка, ни копия не проходят, когда на каталоге назначения нет прав или
    кончилось место. Путь переиспользования обязан ответить отказом, чтобы
    вызывающий скачал файл заново; ответ путём назначения зарегистрировал бы в
    состоянии готовым файл, которого на диске нет.
    """
    from unittest.mock import AsyncMock, MagicMock

    src = tmp_path / "other_chat" / "photos" / "photo.jpg"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"full")

    def refuse(*args, **kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr("tg_export.media.os.link", refuse)
    monkeypatch.setattr("tg_export.media.shutil.copy2", refuse)

    dl = _downloader(MagicMock(), tmp_path)
    dl.state.get_file_any_chat = AsyncMock(return_value={"chat_id": 2, "local_path": str(src)})

    chat_dir = tmp_path / "chat"
    assert await dl._try_link_intra_account(_photo(), chat_dir, chat_id=1) is None
    assert not (chat_dir / "photos" / "photo.jpg").exists()


@pytest.mark.asyncio
async def test_two_files_with_the_same_name_do_not_land_on_one_path(tmp_path, monkeypatch):
    """Замок берётся по file_id, а борьба идёт за имя в каталоге назначения.

    Два разных файла, у которых совпадает имя исходника, проходят проверку
    «место свободно» одновременно и оба пишут по одному пути: первый делает
    ссылку, второй копирует поверх неё. На диске остаётся одно содержимое, а в
    состоянии — две записи, ссылающиеся на него.
    """
    import threading
    from unittest.mock import AsyncMock, MagicMock

    import tg_export.media as media_module

    sources = {}
    for file_id, payload in ((1, b"first"), (2, b"second file")):
        src = tmp_path / f"other_{file_id}" / "photos" / "photo.jpg"
        src.parent.mkdir(parents=True)
        src.write_bytes(payload)
        sources[file_id] = src

    chat_dir = tmp_path / "chat"
    dl = _downloader(MagicMock(), tmp_path)

    async def get_file_any_chat(file_id):
        return {"chat_id": 2, "local_path": str(sources[file_id])}

    dl.state.get_file_any_chat = AsyncMock(side_effect=get_file_any_chat)

    # Барьер держит обе корутины после проверки «путь свободен» и до записи:
    # без него исход зависит от планировщика потоков.
    barrier = threading.Barrier(2, timeout=5)
    original = media_module._link_or_copy

    def link_or_copy(src, dst):
        barrier.wait()
        return original(src, dst)

    monkeypatch.setattr(media_module, "_link_or_copy", link_or_copy)

    msg1, msg2 = MagicMock(id=11), MagicMock(id=12)
    results = await asyncio.gather(
        dl.download(msg1, _photo(file_id=1, size=len(b"first")), chat_dir, 1),
        dl.download(msg2, _photo(file_id=2, size=len(b"second file")), chat_dir, 1),
    )

    (first, _), (second, _) = results
    assert first is not None and second is not None
    assert first != second, "оба файла записаны по одному пути"
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second file"


def test_a_long_name_fits_the_progress_column():
    """Ширина и срез были двумя несвязанными числами: 40 и 37.

    Правка одного из них делала строку длиннее колонки. Срез вычисляется из
    ширины, а тест сверяется с константой, а не с литералом.
    """
    from tg_export.media import _PROGRESS_NAME_WIDTH, _progress_name

    short = "photo_1.jpg"
    assert _progress_name(short) == short

    fitted = _progress_name("x" * 100)
    assert len(fitted) == _PROGRESS_NAME_WIDTH
    assert fitted.endswith("...")


def test_a_sibling_database_is_opened_once_for_the_whole_export(tmp_path):
    """Соединение с соседней базой открывалось на каждый файл.

    Открытие стоит обращения к файлу, чтения схемы и холодного кэша страниц --
    тот же довод, по которому рендер держит одно соединение на чат. Здесь цена
    выше: не на месяц, а на файл, и умножается на число соседних выгрузок.
    """
    import sqlite3

    from tg_export.media import _SiblingReaders

    db_path = tmp_path / "sibling.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE files (file_id integer, local_path text, status text)")
    conn.execute("INSERT INTO files VALUES (7, '/tmp/x.jpg', 'done')")
    conn.commit()
    conn.close()

    opened: list[str] = []
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        opened.append(str(args[0]) if args else "")
        return real_connect(*args, **kwargs)

    readers = _SiblingReaders()
    sqlite3.connect = counting_connect
    try:
        assert readers.lookup(db_path, 7) == "/tmp/x.jpg"
        assert readers.lookup(db_path, 8) is None
        assert readers.lookup(db_path, 7) == "/tmp/x.jpg"
    finally:
        sqlite3.connect = real_connect
        readers.close()

    assert len(opened) == 1, f"на соседнюю базу должно открываться одно соединение, открыто: {opened}"


@pytest.mark.asyncio
async def test_a_snapshot_of_active_downloads_keeps_the_values_it_was_taken_at(tmp_path):
    """Снимок обещал согласованную копию, а копировал ссылки на живые записи.

    Поток отрисовки Live читает `filename`, `received` и `total` уже вне замка,
    тогда как колбэк прогресса правил поля той же записи из цикла событий: в
    один кадр попадали `received` от нового вызова и `total`, ещё равный нулю,
    -- rich получал `completed` без `total` и перерисовывал полосу назад.
    """
    from unittest.mock import AsyncMock, MagicMock

    chat_dir = tmp_path / "chat"
    seen = []

    async def download_media(tl_message, target_dir, progress_cb):
        progress_cb(10, 100)
        seen.append(dl.snapshot_active_downloads()[10])
        progress_cb(50, 100)
        seen.append(dl.snapshot_active_downloads()[10])
        path = Path(target_dir) / "photo.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")
        return str(path)

    api = MagicMock()
    api.download_media = AsyncMock(side_effect=download_media)
    dl = _downloader(api, tmp_path)

    msg = MagicMock()
    msg.id = 10
    msg.file = None

    await dl.download(msg, _photo(), chat_dir, chat_id=1)

    assert [(p.received, p.total) for p in seen] == [(10, 100), (50, 100)]


def test_picking_a_free_name_does_not_rescan_the_names_already_given_out(tmp_path, monkeypatch):
    """Подбор имени начинался с нуля на каждом файле и опрашивал ФС на каждого кандидата.

    Загрузка идёт во временный каталог, где ничего нет, поэтому Telegram
    всякий раз отвечает базовым именем: одноимённые файлы одного чата --
    стикеры, пересланные снимки, `document.pdf` -- выстраиваются в сплошную
    цепочку `имя`, `имя (1)`, `имя (2)`, и k-й из них стоил k системных
    вызовов. Перебор идёт в потоке цикла событий, останавливая и соседние
    загрузки, и обмен с сервером.
    """
    import tg_export.media as media_module
    from tg_export.media import TargetRegistry

    calls = []
    real_size = media_module._size_or_none

    def counting_size(path):
        calls.append(path)
        return real_size(path)

    monkeypatch.setattr(media_module, "_size_or_none", counting_size)

    registry = TargetRegistry()
    files = 200
    for _ in range(files):
        with registry.claim(tmp_path, "photo.jpg", 0, reuse=False) as (path, _reused):
            path.write_bytes(b"x")

    assert len(calls) <= 2 * files, f"опросов файловой системы {len(calls)} на {files} файлов"


def _sibling_export(tmp_path, *, local_path, file_id=1):
    """Соседняя выгрузка: база `state.db` рядом с медиа и одна запись `done` в ней."""
    import sqlite3

    root = tmp_path / "sibling"
    root.mkdir(exist_ok=True)
    db_path = root / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE files (file_id integer, local_path text, status text)")
    conn.execute("INSERT INTO files VALUES (?, ?, 'done')", (file_id, str(local_path)))
    conn.commit()
    conn.close()
    return db_path


def test_a_path_inside_the_sibling_tree_is_accepted(tmp_path):
    """Соседняя база -- внешний ввод: путь принимается только внутри её дерева."""
    from tg_export.media import _is_sibling_path_safe

    db_path = tmp_path / "sibling" / "state.db"
    db_path.parent.mkdir()
    inside = db_path.parent / "chat" / "photos" / "photo.jpg"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"data")

    assert _is_sibling_path_safe(inside, db_path)


def test_a_path_outside_the_sibling_tree_is_rejected(tmp_path):
    """Подделанная база может указать на /etc/passwd или на ссылку наружу.

    Проверка объявлена защитой от внешнего ввода, но до этих проверок её не
    исполнял ни один тест: единственный тест, доходивший до слоя связывания,
    подменял поиск заглушкой, возвращающей None.
    """
    from tg_export.media import _is_sibling_path_safe

    db_path = tmp_path / "sibling" / "state.db"
    db_path.parent.mkdir()
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"data")
    link = db_path.parent / "link.jpg"
    link.symlink_to(outside)

    assert not _is_sibling_path_safe(outside, db_path)
    assert not _is_sibling_path_safe(Path("/etc/passwd"), db_path)
    assert not _is_sibling_path_safe(link, db_path), "ссылка наружу ведёт наружу"


def test_a_file_of_the_right_size_is_taken_from_the_sibling_export(tmp_path):
    """Файл соседней выгрузки того же размера переиспользуется, а не качается заново."""
    from unittest.mock import MagicMock

    source = tmp_path / "sibling" / "chat" / "photos" / "photo.jpg"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"data")
    db_path = _sibling_export(tmp_path, local_path=source)

    dl = _downloader(MagicMock(), tmp_path)
    dl.sibling_db_paths = [db_path]
    chat_dir = tmp_path / "chat"

    linked = dl._link_sibling_blocking(_photo(), chat_dir)

    assert linked is not None
    assert linked.read_bytes() == b"data"
    assert linked.parent == chat_dir / "photos"
    dl._siblings.close()


def test_a_sibling_file_of_another_size_is_not_taken(tmp_path):
    """Совпадение идентификатора без совпадения размера -- не тот файл."""
    from unittest.mock import MagicMock

    source = tmp_path / "sibling" / "chat" / "photos" / "photo.jpg"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"much longer than four bytes")
    db_path = _sibling_export(tmp_path, local_path=source)

    dl = _downloader(MagicMock(), tmp_path)
    dl.sibling_db_paths = [db_path]

    assert dl._link_sibling_blocking(_photo(), tmp_path / "chat") is None
    dl._siblings.close()


def test_a_sibling_pointing_outside_its_tree_gives_nothing(tmp_path):
    """Запись, уводящая за пределы соседней выгрузки, не даёт файла в экспорт."""
    from unittest.mock import MagicMock

    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"data")
    db_path = _sibling_export(tmp_path, local_path=outside)

    dl = _downloader(MagicMock(), tmp_path)
    dl.sibling_db_paths = [db_path]
    chat_dir = tmp_path / "chat"

    assert dl._link_sibling_blocking(_photo(), chat_dir) is None
    dl._siblings.close()


def test_a_leftover_of_either_kind_is_swept_before_a_download(tmp_path):
    """Один приём был написан дважды: свой префикс и своя уборка у загрузки и у проверки.

    Каталог, оставшийся от убитого `run --verify`, не удалял ни один обычный
    прогон, а `verify` не убирал остатки убитой загрузки: каждый уборщик знал
    только свой префикс.
    """
    from unittest.mock import MagicMock

    photos = tmp_path / "chat" / "photos"
    photos.mkdir(parents=True)
    leftovers = [
        photos / ".tg-export-verify-abc",
        photos / ".tg-export-download-def",
        photos / ".tg-export-staging-ghi",
    ]
    for entry in leftovers:
        entry.mkdir()
    kept = photos / "photo.jpg"
    kept.write_bytes(b"data")

    dl = _downloader(MagicMock(), tmp_path)
    dl._clean_stale_staging(photos)

    assert [entry for entry in leftovers if entry.exists()] == []
    assert kept.exists()


def test_parallel_downloads_wait_for_the_first_staging_cleanup(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import MagicMock

    from tg_export import media as media_module

    chat_dir = tmp_path / "chat"
    leftover = chat_dir / "photos" / ".tg-export-staging-abandoned"
    leftover.mkdir(parents=True)
    (leftover / "old.jpg").write_bytes(b"old")
    downloader = _downloader(MagicMock(), tmp_path)

    cleanup_started = Event()
    allow_cleanup = Event()
    second_arrived = Event()
    second_staged = Event()
    cleaned = []
    clean_staging_in = media_module.clean_staging_in
    clean_stale_staging = downloader._clean_stale_staging

    def pause_cleanup(target_dir):
        cleaned.append(target_dir)
        if target_dir == chat_dir / "photos":
            cleanup_started.set()
            assert allow_cleanup.wait(5)
        clean_staging_in(target_dir)

    def observe_cleanup(target_dir):
        second_arrived.set()
        clean_stale_staging(target_dir)

    def stage_photo(photo, staged):
        target, staging, _ = downloader._prepare_target(photo, chat_dir)
        downloaded = staging / photo.file.name
        downloaded.write_bytes(photo.file.name.encode())
        staged.set()
        return downloaded, target

    monkeypatch.setattr(media_module, "clean_staging_in", pause_cleanup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(stage_photo, _photo(file_id=1, name="first.jpg"), Event())
        try:
            assert cleanup_started.wait(5)
            monkeypatch.setattr(downloader, "_clean_stale_staging", observe_cleanup)
            second = pool.submit(stage_photo, _photo(file_id=2, name="second.jpg"), second_staged)
            assert second_arrived.wait(5)
            assert not second_staged.wait(0.3), "вторая загрузка опередила очистку"
            other_chat = tmp_path / "other"
            _, other_staging, _ = downloader._prepare_target(_photo(file_id=3), other_chat)
            other_staging.rmdir()
        finally:
            allow_cleanup.set()

        for future, name in ((first, "first.jpg"), (second, "second.jpg")):
            downloaded, target = future.result(timeout=5)
            final = downloader._move_into_place(downloaded, target)
            assert final.read_bytes() == name.encode()

    assert not leftover.exists()
    assert cleaned == [chat_dir / "photos", other_chat / "photos"]


def test_a_leftover_of_either_kind_is_swept_from_the_whole_tree(tmp_path):
    """Уборка по дереву экспорта знает те же префиксы, что и уборка одного каталога."""
    from tg_export.media import clean_staging

    leftovers = [
        tmp_path / "chat" / "photos" / ".tg-export-verify-abc",
        tmp_path / "chat" / "videos" / ".tg-export-download-def",
        tmp_path / "chat" / "docs" / ".tg-export-staging-ghi",
    ]
    for entry in leftovers:
        entry.mkdir(parents=True)

    clean_staging(tmp_path)

    assert [entry for entry in leftovers if entry.exists()] == []


@pytest.mark.asyncio
async def test_the_media_rule_of_the_chat_decides_what_is_downloaded(tmp_path):
    """Раздел `media` чата, типа или папки разбирался, но до скачивания не доходил.

    Загрузчик создавался один раз с `defaults.media`, и каждый чат качался по
    умолчаниям: настройка, показанная `config -v`, ни на что не влияла.
    """
    from unittest.mock import AsyncMock, MagicMock

    api = MagicMock()
    api.download_media = AsyncMock(return_value=None)
    dl = _downloader(api, tmp_path)
    dl._register_skip = AsyncMock()

    only_documents = MediaConfig(types=["document"], max_file_size_bytes=50 * 1024**2)

    path, status = await dl.download(
        MagicMock(id=7), _photo(), tmp_path, chat_id=1, media_config=only_documents
    )

    assert path is None
    assert status == "skipped_by_type", status


@pytest.mark.asyncio
async def test_without_a_chat_rule_the_defaults_still_apply(tmp_path):
    """Команды помимо экспорта зовут загрузку без настроек чата -- берутся умолчания."""
    from unittest.mock import AsyncMock, MagicMock

    api = MagicMock()
    api.download_media = AsyncMock(return_value=None)
    dl = _downloader(api, tmp_path)
    dl.config = MediaConfig(types=["document"], max_file_size_bytes=50 * 1024**2)
    dl._register_skip = AsyncMock()

    path, status = await dl.download(MagicMock(id=7), _photo(), tmp_path, chat_id=1)

    assert path is None
    assert status == "skipped_by_type", status


@pytest.mark.parametrize(
    ("name", "excluded"),
    [("backup-001.jpg", True), ("my-backup-001.jpg", False), ("Backup-001.jpg", False), (None, False)],
)
def test_filename_mask_matches_the_whole_original_name(name, excluded):
    from tg_export.media import DownloadStatus

    config = MediaConfig(types=["all"], max_file_size_bytes=1000)
    status = check_skip_reason(_photo(name=name), config, exclude_filenames=("backup-*",))
    assert status == (DownloadStatus.skipped_by_name if excluded else None)


@pytest.mark.asyncio
async def test_account_mask_applies_with_chat_media_override(tmp_path):
    from unittest.mock import AsyncMock, MagicMock

    from tg_export.cli.export import _build_downloader
    from tg_export.config import load_config
    from tg_export.media import DownloadStatus
    from tg_export.state import ExportState

    config_path = tmp_path / "account.yaml"
    config_path.write_text(
        "exclude_media_filenames: ['backup-*']\nchats:\n  - id: 1\n    media:\n      types: [all]\n"
    )
    config = load_config(config_path)
    chat_config = config.resolve_chat_config(1, "Example", None)
    assert chat_config is not None
    api = MagicMock(download_media=AsyncMock())
    output = tmp_path / "output"
    async with ExportState(tmp_path / "state.db") as state:
        downloader = _build_downloader(api, state, config, output, 0)
        result = await downloader.download(
            MagicMock(id=42), _photo(name="backup-001.jpg"), output / "chat", 1, chat_config.media
        )
        assert result == (None, DownloadStatus.skipped_by_name)
        entry = await state.get_file(file_id=1, chat_id=1)
        assert entry is not None and entry["status"] == DownloadStatus.skipped_by_name
        assert not await state.get_files_to_verify()

        previous_path = output / "chat" / "photos" / "backup-002.jpg"
        await state.register_file(2, 1, 41, 4, 4, str(previous_path))
        result = await downloader.download(
            MagicMock(id=42), _photo(file_id=2, name="backup-002.jpg"), output / "chat", 1, chat_config.media
        )
        assert result == (None, DownloadStatus.skipped_by_name)
        assert str(previous_path) in await state.get_known_paths(1)

    api.download_media.assert_not_awaited()
    assert not output.exists()
