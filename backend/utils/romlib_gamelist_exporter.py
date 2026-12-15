"""gamelist.xml export into a romlib library's metadata store.

The library is read-only to RomM, so the export is built in a staging folder
and only changed files are sent to romlib, which writes them to both drives.
Media go under `<console>/.media/<type>/`, out of the way of the letter folders.
Media that came from the repo in the first place (a gamelist `file://` cover,
screenshot or other asset) are referenced as they are, never copied again.
"""

import asyncio
import hashlib
import shutil
import tempfile
from pathlib import Path
from xml.etree.ElementTree import Element, ParseError, SubElement

import anyio
from fastapi import Request

from config import ROM_UPLOAD_TMP_BASE
from config.config_manager import PLATFORM_MEDIA_DIRS
from handler.database import db_platform_handler
from handler.filesystem import fs_platform_handler
from handler.romlib_handler import META_MEDIA_DIR, meta_get, meta_list, meta_put
from logger.logger import log
from models.rom import Rom
from utils.filesystem import join_rel_path, place_export_asset
from utils.gamelist_exporter import (
    ExistingGamelist,
    GamelistExporter,
    parse_existing_gamelist,
)

LOCAL_URI = "file://"
GAMELIST_NAME = "gamelist.xml"


def _from_repo(uri: str | None) -> bool:
    return bool(uri) and str(uri).startswith(LOCAL_URI)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _changed_files(staging: Path, stored: dict[str, str]) -> list[tuple[str, Path]]:
    """Staged files whose SHA-256 differs from the stored copy, as (path, file)."""
    return [
        (path.relative_to(staging).as_posix(), path)
        for path in sorted(staging.rglob("*"))
        if path.is_file()
        and stored.get(path.relative_to(staging).as_posix()) != _sha256(path)
    ]


class RomlibGamelistExporter(GamelistExporter):
    """Local gamelist export whose files land in romlib's metadata store."""

    def __init__(self) -> None:
        super().__init__(local_export=True)

    def _collect_assets(self, rom: Rom) -> dict[str, Path]:
        assets = super()._collect_assets(rom)
        if _from_repo(rom.url_cover):
            assets.pop("box2d", None)
        if rom.url_screenshots and all(_from_repo(u) for u in rom.url_screenshots):
            assets.pop("screenshot", None)
        if _from_repo(rom.url_manual):
            assets.pop("manual", None)
        # Extended media read from the repo's own gamelist is already there.
        gl = rom.gamelist_metadata or {}
        repo_paths = {str(v) for k, v in gl.items() if k.endswith("_path") and v}
        for key, source in list(assets.items()):
            if any(str(source).endswith(p) for p in repo_paths):
                assets.pop(key)
        return assets

    def _build_asset_refs(
        self,
        rom: Rom,
        request: Request | None,
        assets: dict[str, Path],
        platform_dir: Path | None = None,
        rel_folder: str = "",
    ) -> dict[str, str]:
        refs: dict[str, str] = {}
        for asset_key, source_path in assets.items():
            subdir = f"{META_MEDIA_DIR}/{PLATFORM_MEDIA_DIRS[asset_key]}"
            dest_name = f"{rom.fs_name_no_ext}{source_path.suffix}"
            rel_path = f"./{join_rel_path(subdir, rel_folder, dest_name)}"
            if platform_dir is not None and not place_export_asset(
                source_path, platform_dir / rel_path
            ):
                continue
            refs[asset_key] = rel_path
        return refs

    def _create_game_element(
        self,
        rom: Rom,
        request: Request | None,
        asset_refs: dict[str, str],
        media_image: str,
        media_thumbnail: str,
        rel_folder: str = "",
    ) -> Element:
        game = super()._create_game_element(
            rom, request, asset_refs, media_image, media_thumbnail, rel_folder
        )
        # RomM's gamelist reader takes the cover from <cover>.
        if "box2d" in asset_refs and game.find("cover") is None:
            SubElement(game, "cover").text = asset_refs["box2d"]
        return game

    async def export_platform_to_file(
        self,
        platform_id: int,
        request: Request | None,
    ) -> bool:
        platform = db_platform_handler.get_platform(platform_id)
        if not platform:
            log.error(f"Platform with ID {platform_id} not found")
            return False
        console = fs_platform_handler.get_platform_fs_structure(platform.fs_slug)
        ROM_UPLOAD_TMP_BASE.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix="romlib-export-", dir=ROM_UPLOAD_TMP_BASE)
        )
        try:
            raw = await meta_get(console, GAMELIST_NAME)
            try:
                existing = (
                    parse_existing_gamelist(raw.decode("utf-8-sig"))
                    if raw
                    else ExistingGamelist()
                )
            except (ParseError, UnicodeDecodeError) as e:
                log.error(f"Not overwriting unreadable {console}/{GAMELIST_NAME}: {e}")
                return False

            xml_content, count = self._build_gamelist_xml(
                platform_id, request=None, platform_dir=staging, existing=existing
            )
            await anyio.Path(staging / GAMELIST_NAME).write_text(
                xml_content, encoding="utf-8"
            )
            stored = await meta_list(console)
            changed = await asyncio.to_thread(_changed_files, staging, stored)
            if changed:
                await meta_put(console, changed)
            log.info(
                f"Exported {count} roms of {console} to romlib: "
                f"{len(changed)} files changed"
            )
            return True
        except Exception as e:
            log.error(f"Failed to export gamelist.xml for {console} to romlib: {e}")
            return False
        finally:
            await asyncio.to_thread(shutil.rmtree, staging, True)


def gamelist_exporter_for(local_export: bool) -> GamelistExporter:
    """The exporter that writes gamelist files where this library keeps them."""
    from handler.romlib_handler import romlib_enabled

    if romlib_enabled():
        return RomlibGamelistExporter()
    return GamelistExporter(local_export=local_export)
