#!/usr/bin/env python3
"""Hash a romlib library beside its drives and store the result in the repo.

A RomM far from the drives would read every byte over the link to hash the
library on its first scan. This runs RomM's own listing and hashing where the
drives are fast (same layout, same config.yml) and stores each console's
results in <console>/.meta/hashes.tsv through romlib, on both drives. A first
scan then reuses them for every file whose size and mtime still match.

Run in the fork's image, with the library mounted at /romm/library, the same
config.yml as the RomM that will scan it, and ROMLIB_URL / ROMLIB_TOKEN set:

    python tools/romlib_hash_export.py                      # every console
    python tools/romlib_hash_export.py --console "Nintendo 64" --workers 4

Resumable: files already stored with the same size and mtime are not read again,
and progress is saved every --save-every seconds. Needs no database.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

import anyio

# Allow running as `python3 tools/romlib_hash_export.py` from backend/.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from config import LIBRARY_BASE_PATH  # noqa: E402
from config.config_manager import config_manager as cm  # noqa: E402
import handler.database  # noqa: E402,F401  (registers every model with SQLAlchemy)
from handler.filesystem import fs_rom_handler  # noqa: E402
from handler.filesystem.roms_handler import FSRom  # noqa: E402
from handler.romlib_handler import meta_get, meta_put, romlib_enabled  # noqa: E402
from handler.romlib_hashes import (  # noqa: E402
    HASHES_COMPLETE,
    HASHES_HEADER,
    HASHES_REL_PATH,
    StoredRom,
    format_rom_lines,
    parse_hashes,
    rows_from_stored,
)
from models.platform import Platform  # noqa: E402
from models.rom import Rom  # noqa: E402
from utils.platform_aliases import resolve_platform_slug  # noqa: E402

SKIP_CONSOLES = {"_Collections"}


def console_folders() -> list[str]:
    excluded = set(cm.get_config().EXCLUDED_PLATFORMS) | SKIP_CONSOLES
    return sorted(
        name
        for name in os.listdir(LIBRARY_BASE_PATH)
        if not name.startswith(".")
        and name not in excluded
        and os.path.isdir(os.path.join(LIBRARY_BASE_PATH, name))
    )


def _rel(path: str, console: str) -> str:
    return path[len(console) + 1 :]


async def save(
    console: str, lines: dict[str, list[str]], complete: bool = False
) -> None:
    body = "\n".join(
        [
            HASHES_HEADER,
            *(line for key in sorted(lines) for line in lines[key]),
            # Marks a pass over the whole console, for whatever waits to scan it.
            *([HASHES_COMPLETE] if complete else []),
        ]
    )
    await meta_put(console, [(HASHES_REL_PATH, (body + "\n").encode("utf-8"))])


async def export_console(console: str, workers: int, save_every: float) -> None:
    cnfg = cm.get_config()
    platform = Platform(
        fs_slug=console, slug=resolve_platform_slug(console, cnfg), name=console
    )
    raw = await meta_get(console, HASHES_REL_PATH)
    stored: dict[str, StoredRom] = parse_hashes(raw.decode("utf-8")) if raw else {}
    fs_roms = await fs_rom_handler.get_roms(platform)
    print(
        f"{console}: {len(fs_roms)} roms, {len(stored)} stored, slug {platform.slug}",
        flush=True,
    )

    lines: dict[str, list[str]] = {}
    state: dict[str, float] = {
        "done": 0,
        "read": 0,
        "last_save": time.monotonic(),
        "dirty": False,
    }
    sem = asyncio.Semaphore(workers)
    save_lock = asyncio.Lock()

    async def one(fs_rom: FSRom) -> None:
        async with sem:
            rom = Rom(fs_name=fs_rom["fs_name"], fs_path=fs_rom["fs_path"])
            rom.platform = platform
            key = _rel(rom.full_path, console)
            previous = stored.get(key)
            existing = rows_from_stored(rom, console, previous) if previous else None
            parsed = await fs_rom_handler.get_rom_files(
                rom,
                calculate_hashes=True,
                extract_title_ids=False,
                existing_files=existing if existing is not None else [],
                cnfg=cnfg,
            )
            lines[key] = format_rom_lines(
                console,
                rom.full_path,
                parsed.crc_hash,
                parsed.md5_hash,
                parsed.sha1_hash,
                parsed.ra_hash,
                parsed.rom_files,
            )
            state["done"] += 1
            if parsed.top_level_changed or existing is None:
                state["read"] += 1
                state["dirty"] = True
        if state["dirty"] and time.monotonic() - state["last_save"] > save_every:
            async with save_lock:
                if time.monotonic() - state["last_save"] > save_every:
                    state["last_save"] = time.monotonic()
                    state["dirty"] = False
                    await save(
                        console,
                        dict(lines)
                        | {
                            k: format_stored(console, k, v)
                            for k, v in stored.items()
                            if k not in lines
                        },
                    )
                    print(
                        f"  {console}: {state['done']}/{len(fs_roms)} "
                        f"({state['read']} read)",
                        flush=True,
                    )

    results = await asyncio.gather(*(one(r) for r in fs_roms), return_exceptions=True)
    for fs_rom, result in zip(fs_roms, results, strict=True):
        if isinstance(result, BaseException):
            print(f"  failed {fs_rom['fs_path']}/{fs_rom['fs_name']}: {result}")
    # Roms gone from disk drop out of the file; failed ones keep their old lines.
    for key, previous in stored.items():
        if (
            key not in lines
            and await anyio.Path(LIBRARY_BASE_PATH, console, key).exists()
        ):
            lines[key] = format_stored(console, key, previous)
    await save(console, lines, complete=True)
    print(f"{console}: done, {state['done']} roms, {state['read']} read", flush=True)


def format_stored(console: str, key: str, stored: StoredRom) -> list[str]:
    rom = Rom(
        fs_name=key.rsplit("/", 1)[-1], fs_path=f"{console}/{key}".rsplit("/", 1)[0]
    )
    rows = rows_from_stored(rom, console, stored) or []
    return format_rom_lines(
        console,
        rom.full_path,
        stored.crc_hash,
        stored.md5_hash,
        stored.sha1_hash,
        stored.ra_hash,
        rows,
    )


async def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--console", action="append", help="only these console folders")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--save-every", type=float, default=600.0, help="seconds")
    args = ap.parse_args()
    if not romlib_enabled():
        sys.exit("ROMLIB_URL is not set")
    consoles = args.console or console_folders()
    for console in consoles:
        await export_console(console, args.workers, args.save_every)


if __name__ == "__main__":
    asyncio.run(main())
