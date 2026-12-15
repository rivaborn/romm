"""Client for romlib, the API that owns the library when ROMLIB_URL is set.

The library is then a ROM repo laid out as <console>/<letter>/<game> on drives
that only romlib writes to (both copies, journaled). RomM reads it directly,
forwards uploads to romlib and stores exported metadata through romlib's
metadata store (<console>/gamelist.xml, .media/, .meta/).
"""

import asyncio
import hashlib
import io
import re
import tarfile
import tempfile
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import anyio
import httpx2

from config import LIBRARY_BASE_PATH, ROMLIB_TOKEN, ROMLIB_URL
from logger.logger import log
from utils.context import create_httpx_async_client

# The folder romlib files a game under: A-Z, or # for anything else.
LETTER_DIR_RE: Final = re.compile(r"[A-Z#]")
META_MEDIA_DIR: Final = ".media"
META_HASHES_PATH: Final = ".meta/hashes.tsv"
META_BATCH_BYTES: Final = 64 * 1024 * 1024
UPLOAD_CHUNK_BYTES: Final = 1024 * 1024
TIMEOUT: Final = httpx2.Timeout(60.0, read=None, write=None)


class RomlibError(Exception):
    """romlib refused or failed a request."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f"romlib answered {status_code}: {message}")


def romlib_enabled() -> bool:
    return bool(ROMLIB_URL)


def _headers(auth: bool = False) -> dict[str, str]:
    headers = {"User-Agent": "romm-romlib"}
    if auth and ROMLIB_TOKEN:
        headers["Authorization"] = f"Bearer {ROMLIB_TOKEN}"
    return headers


def _raise_for(response: httpx2.Response) -> None:
    if response.status_code < 400:
        return
    try:
        message = response.json().get("error", response.text)
    except ValueError:
        message = response.text
    raise RomlibError(response.status_code, str(message)[:500])


def library_path_parts(location: Path) -> tuple[str, str]:
    """The console folder and the romlib `path` of a file in the library.

    romlib picks the letter folder itself, so it is dropped from the path:
    `<console>/L/Game (USA)/disc 1.bin` -> ("<console>", "Game (USA)/disc 1.bin").

    Raises:
        ValueError: when the file is not inside a console folder of the library.
    """
    parts = location.resolve().relative_to(Path(LIBRARY_BASE_PATH).resolve()).parts
    if len(parts) < 2:
        raise ValueError(f"{location} is not inside a console folder")
    console, rest = parts[0], list(parts[1:])
    if len(rest) >= 2 and LETTER_DIR_RE.fullmatch(rest[0]):
        rest = rest[1:]
    return console, "/".join(rest)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(UPLOAD_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def _file_chunks(path: Path) -> AsyncIterator[bytes]:
    async with await anyio.open_file(path, "rb") as f:
        while chunk := await f.read(UPLOAD_CHUNK_BYTES):
            yield chunk


async def add_game_file(location: Path, staged: Path) -> dict[str, Any]:
    """Send a staged upload to romlib, which writes it to both drives.

    Args:
        location: Where the file belongs in the library (its letter folder may
            be missing; romlib adds it).
        staged: The uploaded bytes, outside the library.
    Returns:
        romlib's journal entry for the operation.
    Raises:
        RomlibError: romlib refused the file (409 when the name is taken).
    """
    console, rel_path = library_path_parts(location)
    sha256 = await asyncio.to_thread(sha256_file, staged)
    size = (await anyio.Path(staged).stat()).st_size
    headers = _headers(auth=True) | {
        "Content-Length": str(size),
        "Content-Type": "application/octet-stream",
    }
    async with create_httpx_async_client() as client:
        response = await client.post(
            f"{ROMLIB_URL}/api/v1/games",
            params={"console": console, "path": rel_path, "sha256": sha256},
            content=_file_chunks(staged),
            headers=headers,
            timeout=TIMEOUT,
        )
    _raise_for(response)
    log.info(f"romlib stored {console}/{rel_path} ({size} bytes)")
    operation: dict[str, Any] = response.json()
    return operation


async def meta_list(console: str) -> dict[str, str]:
    """Path -> SHA-256 of every metadata file of a console."""
    async with create_httpx_async_client() as client:
        response = await client.get(
            f"{ROMLIB_URL}/api/v1/meta/{quote(console, safe='')}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
    _raise_for(response)
    return {f["path"]: f["sha256"] for f in response.json()["files"]}


async def meta_get(console: str, path: str) -> bytes | None:
    """A console's metadata file, or None when there is none."""
    async with create_httpx_async_client() as client:
        response = await client.get(
            f"{ROMLIB_URL}/api/v1/meta/{quote(console, safe='')}/{quote(path)}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
    if response.status_code == 404:
        return None
    _raise_for(response)
    return response.content


async def _post_tar(console: str, members: Sequence[tuple[str, Path | bytes]]) -> None:
    with tempfile.TemporaryFile() as buf:
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for rel, source in members:
                if isinstance(source, bytes):
                    info = tarfile.TarInfo(rel)
                    info.size = len(source)
                    tar.addfile(info, io.BytesIO(source))
                else:
                    tar.add(str(source), arcname=rel, recursive=False)
        size = buf.tell()
        buf.seek(0)
        body = buf.read()
    async with create_httpx_async_client() as client:
        response = await client.post(
            f"{ROMLIB_URL}/api/v1/meta/{quote(console, safe='')}",
            content=body,
            headers=_headers(auth=True)
            | {"Content-Type": "application/x-tar", "Content-Length": str(size)},
            timeout=TIMEOUT,
        )
    _raise_for(response)


async def meta_put(console: str, files: Sequence[tuple[str, Path | bytes]]) -> int:
    """Store metadata files on both drives, in tar batches of about 64 MB.

    Args:
        console: The console folder.
        files: (path relative to the console folder, local file or bytes).
    Returns:
        How many files were sent.
    """
    batch: list[tuple[str, Path | bytes]] = []
    batch_bytes = 0
    for rel, source in files:
        batch.append((rel, source))
        batch_bytes += (
            len(source) if isinstance(source, bytes) else source.stat().st_size
        )
        if batch_bytes >= META_BATCH_BYTES:
            await _post_tar(console, batch)
            batch, batch_bytes = [], 0
    if batch:
        await _post_tar(console, batch)
    return len(files)
