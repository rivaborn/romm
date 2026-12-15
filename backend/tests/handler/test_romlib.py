import os
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element

import anyio
import httpx2
import pytest

from config import LIBRARY_BASE_PATH
from exceptions.fs_exceptions import LibraryManagedByRomlibException
from handler import romlib_handler
from handler.filesystem.roms_handler import FSRomsHandler
from handler.rom_upload import UploadDestination, commit_upload, staging_path
from handler.romlib_hashes import (
    HASHES_HEADER,
    RomlibHashStore,
    format_rom_lines,
    parse_hashes,
)
from models.platform import Platform
from models.rom import Rom, RomFile
from utils.romlib_gamelist_exporter import RomlibGamelistExporter

FAKE_CRC = "deadbeef"
FAKE_MD5 = "0" * 32
FAKE_SHA1 = "1" * 40


@pytest.fixture
def n64() -> Platform:
    return Platform(id=1, name="Nintendo 64", slug="n64", fs_slug="n64")


@pytest.fixture
def new_rom(n64: Platform) -> Rom:
    """A ROM a scan has just discovered: no id, no stored files."""
    return Rom(
        fs_name="Paper Mario (USA).z64",
        fs_path="n64/roms",
        fs_extension="z64",
        platform=n64,
    )


def _store_with(tmp_path: Path, size: int, mtime: float) -> RomlibHashStore:
    lines = format_rom_lines(
        "n64",
        "n64/roms/Paper Mario (USA).z64",
        FAKE_CRC,
        FAKE_MD5,
        FAKE_SHA1,
        "ra",
        [
            RomFile(
                file_name="Paper Mario (USA).z64",
                file_path="n64/roms",
                file_size_bytes=size,
                last_modified=mtime,
                crc_hash=FAKE_CRC,
                md5_hash=FAKE_MD5,
                sha1_hash=FAKE_SHA1,
                chd_sha1_hash="",
            )
        ],
    )
    meta = tmp_path / "n64" / ".meta"
    meta.mkdir(parents=True)
    (meta / "hashes.tsv").write_text("\n".join([HASHES_HEADER, *lines]) + "\n")
    return RomlibHashStore(str(tmp_path))


def _romlib_on(m: pytest.MonkeyPatch, store: RomlibHashStore | None = None) -> None:
    m.setattr("handler.romlib_handler.romlib_enabled", lambda: True)
    if store is not None:
        m.setattr("handler.romlib_hashes.romlib_hash_store", store)


class TestHashStore:
    def test_lines_round_trip(self):
        members = [{"name": "a.bin", "size": 3, "crc_hash": "1", "md5_hash": "2"}]
        lines = format_rom_lines(
            "Nintendo 64",
            "Nintendo 64/L/Game (USA)",
            "c",
            "m",
            "s",
            "r",
            [
                RomFile(
                    file_name="disc 1.zip",
                    file_path="Nintendo 64/L/Game (USA)",
                    file_size_bytes=12,
                    last_modified=1700000000.123456,
                    crc_hash="c1",
                    md5_hash="m1",
                    sha1_hash="s1",
                    chd_sha1_hash="",
                    archive_members=members,
                )
            ],
        )
        stored = parse_hashes("\n".join([HASHES_HEADER, *lines]))
        rom = stored["L/Game (USA)"]
        assert (rom.crc_hash, rom.md5_hash, rom.sha1_hash, rom.ra_hash) == (
            "c",
            "m",
            "s",
            "r",
        )
        (f,) = rom.files
        assert f.file_dir == "L/Game (USA)"
        assert f.mtime == 1700000000.123456
        assert f.archive_members == members

    @pytest.mark.asyncio
    async def test_new_rom_takes_stored_hashes_without_reading(
        self, new_rom: Rom, tmp_path: Path
    ):
        st = os.stat(Path(LIBRARY_BASE_PATH, "n64/roms/Paper Mario (USA).z64"))
        store = _store_with(tmp_path, st.st_size, st.st_mtime)

        def no_read(*args, **kwargs):
            raise AssertionError("a stored file was read")

        with pytest.MonkeyPatch.context() as m:
            _romlib_on(m, store)
            m.setattr(FSRomsHandler, "_calculate_rom_hashes", no_read)
            parsed = await FSRomsHandler().get_rom_files(new_rom)

        assert (parsed.crc_hash, parsed.md5_hash, parsed.sha1_hash) == (
            FAKE_CRC,
            FAKE_MD5,
            FAKE_SHA1,
        )
        assert parsed.ra_hash == "ra"
        assert parsed.rom_files[0].md5_hash == FAKE_MD5

    @pytest.mark.asyncio
    async def test_changed_file_is_hashed_again(self, new_rom: Rom, tmp_path: Path):
        st = os.stat(Path(LIBRARY_BASE_PATH, "n64/roms/Paper Mario (USA).z64"))
        store = _store_with(tmp_path, st.st_size + 1, st.st_mtime)

        with pytest.MonkeyPatch.context() as m:
            _romlib_on(m, store)
            parsed = await FSRomsHandler().get_rom_files(new_rom)

        assert parsed.md5_hash == "0f343b0931126a20f133d67c2b018a3b"

    @pytest.mark.asyncio
    async def test_store_unused_without_romlib(self, new_rom: Rom, tmp_path: Path):
        st = os.stat(Path(LIBRARY_BASE_PATH, "n64/roms/Paper Mario (USA).z64"))
        store = _store_with(tmp_path, st.st_size, st.st_mtime)

        with pytest.MonkeyPatch.context() as m:
            m.setattr("handler.romlib_hashes.romlib_hash_store", store)
            parsed = await FSRomsHandler().get_rom_files(new_rom)

        assert parsed.md5_hash == "0f343b0931126a20f133d67c2b018a3b"


class TestReadOnlyLibrary:
    @pytest.mark.asyncio
    async def test_writes_are_refused(self):
        handler = FSRomsHandler()
        handler.read_only = True
        with pytest.raises(LibraryManagedByRomlibException) as exc:
            await handler.write_file(b"x", "n64/roms", "new.z64")
        assert exc.value.status_code == 403
        for call in (
            handler.make_directory("n64/new"),
            handler.remove_file("n64/roms/Paper Mario (USA).z64"),
            handler.rename_file("n64/roms/Paper Mario (USA).z64", "x.z64"),
            handler.move_file_or_folder("n64/roms/a", "n64/roms/b"),
            handler.remove_directory("n64/roms"),
        ):
            with pytest.raises(LibraryManagedByRomlibException):
                await call
        assert await anyio.Path(
            LIBRARY_BASE_PATH, "n64/roms/Paper Mario (USA).z64"
        ).is_file()

    @pytest.mark.asyncio
    async def test_reads_still_work(self):
        handler = FSRomsHandler()
        handler.read_only = True
        assert await handler.file_exists("n64/roms/Paper Mario (USA).z64")


class TestRomlibClient:
    def test_letter_folder_is_left_to_romlib(self):
        base = Path(LIBRARY_BASE_PATH)
        assert romlib_handler.library_path_parts(
            base / "Nintendo 64" / "L" / "Game (USA)" / "disc 1.bin"
        ) == ("Nintendo 64", "Game (USA)/disc 1.bin")
        assert romlib_handler.library_path_parts(
            base / "Nintendo 64" / "Game (USA).z64"
        ) == ("Nintendo 64", "Game (USA).z64")
        with pytest.raises(ValueError):
            romlib_handler.library_path_parts(base / "loose.z64")

    @pytest.mark.asyncio
    async def test_add_game_file_streams_to_romlib(self, tmp_path: Path):
        staged = tmp_path / "upload.bin"
        staged.write_bytes(b"rom bytes")
        seen: dict[str, Any] = {}

        def answer(request: httpx2.Request) -> httpx2.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("Authorization")
            seen["length"] = request.headers.get("Content-Length")
            seen["body"] = request.read()
            return httpx2.Response(200, json={"id": "op", "op": "add"})

        with pytest.MonkeyPatch.context() as m:
            m.setattr(romlib_handler, "ROMLIB_URL", "http://romlib.test")
            m.setattr(romlib_handler, "ROMLIB_TOKEN", "t0k")
            m.setattr(
                romlib_handler,
                "create_httpx_async_client",
                lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(answer)),
            )
            op = await romlib_handler.add_game_file(
                Path(LIBRARY_BASE_PATH, "Nintendo 64", "Game (USA).z64"), staged
            )

        assert op["op"] == "add"
        assert seen["url"].startswith("http://romlib.test/api/v1/games?")
        assert "console=Nintendo+64" in seen["url"]
        assert "path=Game+%28USA%29.z64" in seen["url"]
        assert "sha256=" in seen["url"]
        assert seen["auth"] == "Bearer t0k"
        assert seen["length"] == "9"
        assert seen["body"] == b"rom bytes"


class TestUploadForwarding:
    @pytest.mark.asyncio
    async def test_platform_upload_goes_to_romlib(self, tmp_path: Path):
        sent: list[tuple[Path, bytes]] = []

        async def fake_add(location: Path, staged: Path) -> dict[str, str]:
            sent.append((location, await anyio.Path(staged).read_bytes()))
            return {"id": "op"}

        with pytest.MonkeyPatch.context() as m:
            m.setattr("handler.rom_upload.romlib_enabled", lambda: True)
            m.setattr("handler.rom_upload.ROM_UPLOAD_TMP_BASE", tmp_path)
            m.setattr("handler.rom_upload.add_game_file", fake_add)
            location = Path(LIBRARY_BASE_PATH, "n64", "New Game (USA).z64")
            staged = staging_path(location)
            assert staged.is_relative_to(tmp_path)
            staged.write_bytes(b"new")
            result = await commit_upload(
                UploadDestination(rom=None, rel_dir="n64", location=location), staged
            )

        assert result is None
        assert sent == [(location, b"new")]
        assert not await anyio.Path(staged).exists()
        assert not await anyio.Path(location).exists()

    @pytest.mark.asyncio
    async def test_name_taken_is_a_conflict(self, tmp_path: Path):
        from handler.rom_upload import UploadConflictException

        async def taken(location: Path, staged: Path) -> dict[str, str]:
            raise romlib_handler.RomlibError(409, "exists")

        with pytest.MonkeyPatch.context() as m:
            m.setattr("handler.rom_upload.romlib_enabled", lambda: True)
            m.setattr("handler.rom_upload.add_game_file", taken)
            staged = tmp_path / "s"
            staged.write_bytes(b"x")
            with pytest.raises(UploadConflictException):
                await commit_upload(
                    UploadDestination(
                        rom=None,
                        rel_dir="n64",
                        location=Path(LIBRARY_BASE_PATH, "n64", "x.z64"),
                    ),
                    staged,
                )
        assert not await anyio.Path(staged).exists()


class TestRomlibExport:
    def test_media_goes_under_dot_media(self, new_rom: Rom, tmp_path: Path):
        source = tmp_path / "cover.png"
        source.write_bytes(b"png")
        refs = RomlibGamelistExporter()._build_asset_refs(
            new_rom,
            request=None,
            assets={"box2d": source, "screenshot": source},
            platform_dir=tmp_path / "stage",
            rel_folder="P",
        )
        assert refs == {
            "box2d": "./.media/covers/P/Paper Mario (USA).png",
            "screenshot": "./.media/screenshots/P/Paper Mario (USA).png",
        }
        assert (tmp_path / "stage/.media/covers/P/Paper Mario (USA).png").is_file()

    def test_repo_cover_is_not_copied_again(self, new_rom: Rom):
        new_rom.url_cover = "file://n64/.media/covers/Paper Mario (USA).png"
        new_rom.path_cover_l = "roms/1/1/cover/big.png"
        new_rom.url_screenshots = []
        new_rom.path_screenshots = []
        assets = RomlibGamelistExporter()._collect_assets(new_rom)
        assert "box2d" not in assets

    def test_exported_cover_gets_a_cover_tag(self, new_rom: Rom, monkeypatch):
        exporter = RomlibGamelistExporter()
        monkeypatch.setattr(
            "utils.gamelist_exporter.GamelistExporter._create_game_element",
            lambda self, *a, **k: Element("game"),
        )
        game = exporter._create_game_element(
            new_rom, None, {"box2d": "./.media/covers/x.png"}, "", ""
        )
        assert game.findtext("cover") == "./.media/covers/x.png"
