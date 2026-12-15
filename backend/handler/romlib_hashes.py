"""Hashes RomM computed once near the drives, kept in the repo at <console>/.meta/hashes.tsv.

A scan over a slow link would otherwise read every byte of the library to hash
it. `tools/romlib_hash_export.py` runs RomM's own file listing and hashing next
to the drives and stores the result; a first scan turns those lines back into
the file rows RomM keeps, so `get_rom_files` reuses them exactly as it reuses
stored rows on a rescan (same size and mtime, no read).

Format (tab-separated, paths relative to the console folder):
    #romm-hashes  1
    R  <rom path>  <crc>  <md5>  <sha1>  <ra>
    F  <rom path>  <file dir>  <file name>  <size>  <mtime>  <crc>  <md5>  <sha1>  <chd sha1>  <archive members json>
"""

import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from config import LIBRARY_BASE_PATH
from logger.logger import log
from models.rom import Rom, RomFile

HASHES_HEADER: Final = "#romm-hashes\t1"
HASHES_COMPLETE: Final = "#complete"
HASHES_REL_PATH: Final = ".meta/hashes.tsv"


@dataclass
class StoredFile:
    file_dir: str
    file_name: str
    size: int
    mtime: float
    crc_hash: str
    md5_hash: str
    sha1_hash: str
    chd_sha1_hash: str
    archive_members: list[dict[str, Any]] | None


@dataclass
class StoredRom:
    crc_hash: str = ""
    md5_hash: str = ""
    sha1_hash: str = ""
    ra_hash: str = ""
    files: list[StoredFile] = field(default_factory=list)


def _rel(path: str, console: str) -> str:
    """A library-relative path made relative to its console folder."""
    if path == console:
        return ""
    return path[len(console) + 1 :] if path.startswith(f"{console}/") else path


def _join(console: str, rel: str) -> str:
    return f"{console}/{rel}" if rel else console


def parse_hashes(text: str) -> dict[str, StoredRom]:
    roms: dict[str, StoredRom] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        cols = line.split("\t")
        if cols[0] == "R" and len(cols) == 6:
            rom = roms.setdefault(cols[1], StoredRom())
            rom.crc_hash, rom.md5_hash, rom.sha1_hash, rom.ra_hash = cols[2:6]
        elif cols[0] == "F" and len(cols) == 11:
            roms.setdefault(cols[1], StoredRom()).files.append(
                StoredFile(
                    file_dir=cols[2],
                    file_name=cols[3],
                    size=int(cols[4]),
                    mtime=float(cols[5]),
                    crc_hash=cols[6],
                    md5_hash=cols[7],
                    sha1_hash=cols[8],
                    chd_sha1_hash=cols[9],
                    archive_members=json.loads(cols[10]) if cols[10] else None,
                )
            )
    return roms


def format_rom_lines(
    console: str,
    rom_path: str,
    crc_hash: str,
    md5_hash: str,
    sha1_hash: str,
    ra_hash: str,
    rom_files: list[RomFile],
) -> list[str]:
    """The lines recording one ROM, from library-relative paths."""
    rel_rom = _rel(rom_path, console)
    lines = ["\t".join(["R", rel_rom, crc_hash, md5_hash, sha1_hash, ra_hash])]
    for f in rom_files:
        lines.append(
            "\t".join(
                [
                    "F",
                    rel_rom,
                    _rel(f.file_path, console),
                    f.file_name,
                    str(f.file_size_bytes),
                    repr(float(f.last_modified or 0.0)),
                    f.crc_hash or "",
                    f.md5_hash or "",
                    f.sha1_hash or "",
                    f.chd_sha1_hash or "",
                    (
                        json.dumps(f.archive_members, separators=(",", ":"))
                        if f.archive_members
                        else ""
                    ),
                ]
            )
        )
    return lines


class RomlibHashStore:
    """Per-console hashes.tsv, loaded once and reloaded when the file changes."""

    def __init__(self, library_path: str = LIBRARY_BASE_PATH) -> None:
        self.library_path = Path(library_path)
        self._cache: dict[str, tuple[float, dict[str, StoredRom]]] = {}
        self._lock = threading.Lock()

    def load(self, console: str) -> dict[str, StoredRom]:
        path = self.library_path / console / HASHES_REL_PATH
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            return {}
        with self._lock:
            cached = self._cache.get(console)
            if cached and cached[0] == mtime:
                return cached[1]
            try:
                roms = parse_hashes(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                log.warning(f"Ignoring unreadable {path}: {exc}")
                roms = {}
            self._cache[console] = (mtime, roms)
            log.info(f"Loaded stored hashes of {len(roms)} roms for {console}")
            return roms

    def stored_rows(self, rom: Rom) -> list[RomFile] | None:
        """File rows for a ROM from the stored hashes, or None when it has none."""
        console = rom.fs_path.split("/", 1)[0]
        stored = self.load(console).get(_rel(rom.full_path, console))
        return rows_from_stored(rom, console, stored) if stored else None


def rows_from_stored(rom: Rom, console: str, stored: StoredRom) -> list[RomFile] | None:
    """The file rows `get_rom_files` would build, from stored hashes.

    Also gives the ROM its stored ROM-level hashes, which `get_rom_files` keeps
    when no top-level file changed.
    """
    if not stored.files:
        return None
    rom.crc_hash = rom.crc_hash or stored.crc_hash
    rom.md5_hash = rom.md5_hash or stored.md5_hash
    rom.sha1_hash = rom.sha1_hash or stored.sha1_hash
    rom.ra_hash = rom.ra_hash or stored.ra_hash
    return [
        RomFile(
            rom=rom,
            rom_id=rom.id,
            file_name=f.file_name,
            file_path=_join(console, f.file_dir),
            file_size_bytes=f.size,
            last_modified=f.mtime,
            crc_hash=f.crc_hash,
            md5_hash=f.md5_hash,
            sha1_hash=f.sha1_hash,
            chd_sha1_hash=f.chd_sha1_hash,
            archive_members=f.archive_members,
        )
        for f in stored.files
    ]


romlib_hash_store = RomlibHashStore()
