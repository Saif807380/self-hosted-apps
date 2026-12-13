"""The file catalogue and find_files (PRD FR-3): find files by name and metadata.

Every file under the chosen folders and Google Drive gets one row in Postgres:
path, name, kind, size and modified time. Nothing here reads file content.

  - Local folders are walked (os.scandir) every LOCAL_EVERY seconds; at a few
    thousand files that's well under a second, simpler than watching them.
  - Drive is listed with `rclone lsjson`, which reads metadata from Google's API:
    it downloads nothing and doesn't touch the mount's cache.

A root's rows are replaced in one transaction, so a search never sees a
half-written catalogue.
"""

import asyncio
import json
import logging
import os
from collections.abc import Iterator, Sequence
from dataclasses import astuple, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from psycopg_pool import AsyncConnectionPool
from pydantic import Field
from pydantic_ai import RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from daemon.agent import Deps
from daemon.db import DATABASE_DOWN, Database

from .kde_os import Run, run

log = logging.getLogger(__name__)

HOME = Path.home()
LOCAL_ROOTS = tuple(HOME / name for name in ("Documents", "Downloads", "Desktop", "Projects")) + (Path("/srv/media"),)
DRIVE_REMOTE = "gdrive:"
DRIVE_MOUNT = HOME / "gdrive"
LOCAL_EVERY = 120
DRIVE_EVERY = 600
MAX_RESULTS = 20
# Folders never catalogued: tooling, dependencies and build output. Hidden files and
# folders (a leading dot) are skipped too.
SKIPPED_DIRS = frozenset({"node_modules", "__pycache__", "venv", "target", "dist", "build", "vendor"})

KINDS = {
    "document": "pdf doc docx xls xlsx ppt pptx odt ods odp md markdown txt rtf csv tsv",
    "ebook": "epub mobi azw azw3 fb2 djvu",
    "image": "jpg jpeg png gif webp heic heif bmp tif tiff svg raw cr2 nef arw dng avif",
    "video": "mkv mp4 avi mov webm m4v wmv flv mpg mpeg ts",
    "audio": "mp3 flac wav ogg opus m4a aac wma",
    "archive": "zip tar gz tgz bz2 xz zst 7z rar iso",
    "code": "py go js jsx ts tsx java kt c h cpp hpp rs rb php sh bash zsh fish sql html css scss "
            "json yaml yml toml ini conf xml lua swift dart vue svelte",
}
KIND_OF = {ext: kind for kind, exts in KINDS.items() for ext in exts.split()}
Kind = Literal["document", "ebook", "image", "video", "audio", "archive", "code", "other"]


@dataclass(frozen=True)
class Entry:
    path: str
    root: str
    name: str
    relpath: str
    ext: str
    kind: str
    size: int | None
    modified: datetime


def entry(root: Path, path: Path, size: int | None, modified: datetime) -> Entry:
    ext = path.suffix.lower().removeprefix(".")
    return Entry(str(path), str(root), path.name, str(path.relative_to(root)), ext,
                 KIND_OF.get(ext, "other"), size, modified)


def scan_local(root: Path) -> list[Entry]:
    return list(_walk(root, root))


def _walk(root: Path, folder: Path) -> Iterator[Entry]:
    try:
        items = list(os.scandir(folder))
    except OSError:
        return  # unreadable or vanished folder
    for item in items:
        if item.name.startswith("."):
            continue
        try:
            if item.is_dir(follow_symlinks=False):
                if item.name not in SKIPPED_DIRS:
                    yield from _walk(root, Path(item.path))
            elif item.is_file(follow_symlinks=False):
                stat = item.stat(follow_symlinks=False)
                modified = datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                yield entry(root, Path(item.path), stat.st_size, modified)
        except OSError:
            continue


async def scan_drive(run: Run = run) -> list[Entry]:
    """Drive's files from Google's API through rclone; paths point into the mount.

    Drive allows two files with the same name in one folder. The mount shows only
    one of them, so the catalogue keeps one per path too: the most recently modified."""
    listing = json.loads(await run(["rclone", "lsjson", "-R", "--files-only", DRIVE_REMOTE]))
    newest: dict[str, Entry] = {}
    for item in listing:
        if any(part.startswith(".") for part in Path(item["Path"]).parts):
            continue
        found = entry(DRIVE_MOUNT, DRIVE_MOUNT / item["Path"], item["Size"] if item.get("Size", -1) >= 0 else None,
                      datetime.fromisoformat(item["ModTime"]))
        if found.path not in newest or found.modified > newest[found.path].modified:
            newest[found.path] = found
    return list(newest.values())


async def replace_root(pool: AsyncConnectionPool, root: Path, entries: Sequence[Entry]) -> None:
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("DELETE FROM files WHERE root = %s", (str(root),))
        async with conn.cursor() as cursor, cursor.copy(
            "COPY files (path, root, name, relpath, ext, kind, size, modified) FROM STDIN"
        ) as copy:
            for item in entries:
                await copy.write_row(astuple(item))


class Catalogue:
    """Keeps the files table in step with the chosen folders and Drive."""

    def __init__(self, local_roots: Sequence[Path] = LOCAL_ROOTS, drive: bool = True, run: Run = run) -> None:
        self._local_roots = local_roots
        self._drive = drive
        self._run = run

    async def refresh_local(self, pool: AsyncConnectionPool) -> None:
        for root in self._local_roots:
            entries = await asyncio.to_thread(scan_local, root)
            await replace_root(pool, root, entries)

    async def refresh_drive(self, pool: AsyncConnectionPool) -> None:
        await replace_root(pool, DRIVE_MOUNT, await scan_drive(self._run))

    async def keep_fresh(self, db: Database) -> None:
        """Runs until cancelled. A failed refresh (the database or Drive unreachable) is
        logged and tried again next round."""
        drive_due = 0.0
        while True:
            loop_time = asyncio.get_running_loop().time()
            refreshes = [self.refresh_local]
            if self._drive and loop_time >= drive_due:
                refreshes.append(self.refresh_drive)
                drive_due = loop_time + DRIVE_EVERY
            for refresh in refreshes:
                try:
                    await db.ready()  # migrations, if the database was down at startup
                    await refresh(db.pool)
                except DATABASE_DOWN as exc:
                    log.warning("catalogue refresh skipped, database unavailable: %s", exc)
                except Exception:
                    log.warning("catalogue refresh failed: %s", refresh.__name__, exc_info=True)
            await asyncio.sleep(LOCAL_EVERY)


def files_toolset() -> FunctionToolset[Deps]:
    async def find_files(
        ctx: RunContext[Deps],
        name: str = "",
        kind: Kind | None = None,
        extension: str | None = None,
        folder: str | None = None,
        modified_after: date | None = None,
        modified_before: date | None = None,
        larger_than_mb: Annotated[float, Field(ge=0)] | None = None,
    ) -> str:
        """Find files by name and metadata in the user's folders and Google Drive. Matching
        is typo-tolerant. Returns up to 20 paths with type, size and modified time (local);
        never content. Without `name`, the most recently modified come first.

        Args:
            name: words from the file or folder name, e.g. "thailand itinerary". Empty: any.
            kind: document (PDF, Office, Markdown, text), ebook, image, video, audio, archive, code, other.
            extension: e.g. "pdf", without the dot.
            folder: part of the path, e.g. "gdrive" for Google Drive only, or "Projects".
            modified_after: only files changed on or after this date.
            modified_before: only files changed before this date.
            larger_than_mb: only files bigger than this.
        """
        found, total = await find(ctx.deps.pool, name, kind=kind, extension=extension, folder=folder,
                                  modified_after=modified_after, modified_before=modified_before,
                                  larger_than_mb=larger_than_mb)
        if not found:
            return "No files match. Try fewer words or other filters."
        lines = [f"{shown_path(r['path'])}  {r['kind']}  {human_size(r['size'])}  {r['modified'].astimezone():%Y-%m-%d %H:%M}"
                 for r in found]
        more = f"\n…and {total - len(found)} more; narrow the search." if total > len(found) else ""
        return "\n".join(lines) + more

    return FunctionToolset([Tool(find_files)])


# How closely a query word must match some word of the path (pg_trgm word_similarity).
WORD_MATCH = 0.5


async def find(
    pool: AsyncConnectionPool,
    name: str = "",
    *,
    kind: str | None = None,
    extension: str | None = None,
    folder: str | None = None,
    modified_after: date | None = None,
    modified_before: date | None = None,
    larger_than_mb: float | None = None,
    limit: int = MAX_RESULTS,
) -> tuple[list[dict], int]:
    """Matching files, best first, and how many matched in all. Every word of `name` must
    appear in the path, exactly or nearly; matches in the file name rank above folder names."""
    words = [w for w in name.lower().split() if w]
    conditions, params = [], {}
    for n, word in enumerate(words):
        params[f"w{n}"] = word
        conditions.append(f"(lower(relpath) LIKE '%%' || %(w{n})s || '%%'"
                          f" OR word_similarity(%(w{n})s, lower(relpath)) >= {WORD_MATCH})")
    filters = [
        ("kind = %(kind)s", "kind", kind),
        ("ext = %(ext)s", "ext", extension.lower().removeprefix(".") if extension else None),
        ("lower(path) LIKE '%%' || %(folder)s || '%%'", "folder", folder.lower() if folder else None),
        ("modified >= %(after)s", "after", modified_after),
        ("modified < %(before)s", "before", modified_before),
        ("size > %(min_bytes)s", "min_bytes", int(larger_than_mb * 1024 * 1024) if larger_than_mb is not None else None),
    ]
    for condition, key, value in filters:
        if value is not None:
            conditions.append(condition)
            params[key] = value
    score = " + ".join(
        f"2 * word_similarity(%(w{n})s, lower(name)) + word_similarity(%(w{n})s, lower(relpath))"
        for n in range(len(words))
    )
    order = f"{score} DESC, modified DESC" if score else "modified DESC"
    where = " AND ".join(conditions) or "true"
    async with pool.connection() as conn:
        cursor = await conn.execute(
            f"SELECT path, kind, size, modified, count(*) OVER () AS total FROM files WHERE {where}"
            f" ORDER BY {order} LIMIT %(limit)s",
            params | {"limit": limit},
        )
        rows = await cursor.fetchall()
    total = rows[0][4] if rows else 0
    return [{"path": p, "kind": k, "size": s, "modified": m} for p, k, s, m, _ in rows], total


def shown_path(path: str) -> str:
    return "~/" + path.removeprefix(str(HOME) + "/") if path.startswith(str(HOME) + "/") else path


def human_size(size: int | None) -> str:
    if size is None:
        return "Google Doc"
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""
