"""Search inside documents (PRD FR-3.5): text from document-kind files only.

A background worker extracts each new or changed document once and stores it
in Postgres as passages with a full-text index. Images, video, audio, archives,
code, keys and e-books are never read: only files the catalogue (files.py)
calls documents.

  - Local files are read from disk.
  - Drive files are downloaded with `rclone cat`, not read through the mount:
    the mount shows Google Docs as empty files (their size is unknown until
    exported), and this keeps extraction out of the mount's cache. Google Docs
    arrive exported as Office files.
  - PDFs: pypdfium2. Spreadsheets: openpyxl. Word, PowerPoint and OpenDocument
    files are zip archives of XML, read with the standard library.
  - Scanned PDFs have no text layer and give nothing: there is no OCR.

The subprocess for rclone takes an argument list, never a shell string, and the
Drive path is one argument prefixed with the remote's name, so it can't be read
as an option.
"""

import asyncio
import io
import logging
import re
import warnings
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

import openpyxl
import pypdfium2
from psycopg_pool import AsyncConnectionPool
from pydantic_ai import RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from daemon.agent import Deps
from daemon.db import DATABASE_DOWN, Database

from .files import DRIVE_MOUNT, DRIVE_REMOTE, HOME, shown_path

log = logging.getLogger(__name__)

EVERY = 120
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
PASSAGE_CHARS = 1500
READ_CHARS = 12_000  # about 3K tokens per read_document call
SEARCH_RESULTS = 5
DOWNLOAD_TIMEOUT = 120
TEXT_TYPES = {"md", "markdown", "txt", "csv", "tsv"}
# Zip members holding the text of each Office / OpenDocument type (prefixes).
XML_TEXT = {
    "docx": ("word/document.xml",),
    "pptx": ("ppt/slides/slide",),
    "odt": ("content.xml",),
    "odp": ("content.xml",),
    "ods": ("content.xml",),
}
MAX_XML_BYTES = 50 * 1024 * 1024  # uncompressed, per zip member: no zip bombs

Download = Callable[[str], Awaitable[bytes]]


class Unreadable(Exception):
    """Why a document gave no text; stored so it isn't retried until the file changes."""


@dataclass(frozen=True)
class Pending:
    path: str
    root: str
    relpath: str
    ext: str
    size: int | None
    modified: datetime


def extract_text(data: bytes, ext: str) -> str:
    match ext:
        case "pdf":
            return pdf_text(data)
        case "xlsx":
            return xlsx_text(data)
        case "rtf":
            return rtf_text(data.decode("utf-8", errors="replace"))
        case _ if ext in XML_TEXT:
            return zipped_xml_text(data, XML_TEXT[ext])
        case _ if ext in TEXT_TYPES:
            return data.decode("utf-8", errors="replace")
    raise Unreadable(f"no text reader for .{ext} files")


def pdf_text(data: bytes) -> str:
    try:
        document = pypdfium2.PdfDocument(data)
    except pypdfium2.PdfiumError as exc:
        reason = "password-protected" if "password" in str(exc).lower() else "not a valid PDF"
        raise Unreadable(reason) from exc
    try:
        pages = []
        for page in document:
            textpage = page.get_textpage()
            pages.append(textpage.get_text_range())
            textpage.close()
            page.close()
        return "\n\n".join(pages)
    finally:
        document.close()


def xlsx_text(data: bytes) -> str:
    with warnings.catch_warnings():  # "no default style" on Google Sheets exports: harmless
        warnings.simplefilter("ignore", UserWarning)
        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        lines = []
        for sheet in workbook.worksheets:
            lines.append(f"## {sheet.title}")
            for row in sheet.iter_rows(values_only=True):
                cells = [str(cell) for cell in row if cell is not None]
                if cells:
                    lines.append(" | ".join(cells))
        return "\n".join(lines)
    finally:
        workbook.close()


def zipped_xml_text(data: bytes, prefixes: tuple[str, ...]) -> str:
    """Paragraphs (w:p, a:p, text:p, text:h) from the archive's text XML, in order."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise Unreadable("not a valid Office or OpenDocument file") from exc
    with archive:
        members = sorted(
            (m for m in archive.infolist() if m.filename.startswith(prefixes) and m.filename.endswith(".xml")),
            key=lambda m: [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", m.filename)],
        )
        paragraphs = []
        for member in members:
            if member.file_size > MAX_XML_BYTES:
                raise Unreadable("a part of the file is too large to read")
            root = ElementTree.fromstring(archive.read(member))
            for element in root.iter():
                if element.tag.rsplit("}", 1)[-1] in ("p", "h"):
                    if text := "".join(element.itertext()).strip():
                        paragraphs.append(text)
        return "\n".join(paragraphs)


def rtf_text(rtf: str) -> str:
    """Plain text from RTF, roughly: control words and groups dropped."""
    text = re.sub(r"\\par[d]?\b", "\n", rtf)
    text = re.sub(r"\\'[0-9a-f]{2}|\\[a-z]+-?\d* ?|[{}]", "", text)
    return text


def split_passages(text: str, size: int = PASSAGE_CHARS) -> list[str]:
    """Passages of about `size` characters, broken at line ends where possible."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    passages, current = [], ""
    for line in filter(None, lines):
        while len(line) > size:  # one very long line (PDF pages often are)
            cut = line.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            if current:
                passages.append(current)
                current = ""
            passages.append(line[:cut])
            line = line[cut:].lstrip()
        if current and len(current) + 1 + len(line) > size:
            passages.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    if current:
        passages.append(current)
    return passages


async def download_drive(relpath: str) -> bytes:
    """A Drive file's bytes, with Google Docs exported to Office formats."""
    process = await asyncio.create_subprocess_exec(
        "rclone", "cat", f"{DRIVE_REMOTE}{relpath}",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), DOWNLOAD_TIMEOUT)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise Unreadable("Drive download timed out") from None
    if process.returncode != 0:
        raise Unreadable(f"Drive download failed: {err.decode(errors='replace').strip()[:200]}")
    return out


class Library:
    """Keeps the passages table in step with the catalogue's documents."""

    def __init__(self, download: Download = download_drive) -> None:
        self._download = download

    async def keep_extracted(self, db: Database) -> None:
        """Runs until cancelled; each round extracts what's new or changed."""
        while True:
            try:
                await db.ready()
                await self.extract_pending(db.pool)
            except DATABASE_DOWN as exc:
                log.warning("document extraction skipped, database unavailable: %s", exc)
            except Exception:
                log.warning("document extraction round failed", exc_info=True)
            await asyncio.sleep(EVERY)

    async def extract_pending(self, pool: AsyncConnectionPool) -> int:
        async with pool.connection() as conn:
            await conn.execute(
                "DELETE FROM documents d WHERE NOT EXISTS"
                " (SELECT 1 FROM files f WHERE f.path = d.path AND f.kind = 'document')"
            )
            cursor = await conn.execute(
                "SELECT f.path, f.root, f.relpath, f.ext, f.size, f.modified FROM files f"
                " LEFT JOIN documents d ON d.path = f.path"
                " WHERE f.kind = 'document' AND (d.path IS NULL OR d.modified <> f.modified)"
                " ORDER BY f.root = %s, f.size NULLS LAST",  # local first, small first
                (str(DRIVE_MOUNT),),
            )
            pending = [Pending(*row) for row in await cursor.fetchall()]
        for document in pending:
            passages, problem = await self._passages(document)
            await store(pool, document, passages, problem)
        if pending:
            log.info("extracted text from %d documents", len(pending))
        return len(pending)

    async def _passages(self, document: Pending) -> tuple[list[str], str | None]:
        try:
            if document.size is not None and document.size > MAX_FILE_BYTES:
                raise Unreadable("larger than 50 MB")
            if document.root == str(DRIVE_MOUNT):
                data = await self._download(document.relpath)
            else:
                data = await asyncio.to_thread(Path(document.path).read_bytes)
            if data and not data.strip(b"\0"):
                raise Unreadable("all zero bytes: the file is damaged where it's stored")
            text = await asyncio.to_thread(extract_text, data, document.ext)
        except Unreadable as exc:
            return [], str(exc)
        except Exception as exc:
            log.info("couldn't read %s", document.path, exc_info=True)
            return [], f"couldn't read it ({type(exc).__name__})"
        passages = split_passages(text[:MAX_TEXT_CHARS])
        return passages, None if passages else "no text found (a scan or an empty file?)"


async def store(pool: AsyncConnectionPool, document: Pending, passages: list[str], problem: str | None) -> None:
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO documents (path, modified, passages, problem) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (path) DO UPDATE SET modified = EXCLUDED.modified, passages = EXCLUDED.passages,"
            " problem = EXCLUDED.problem, extracted_at = now()",
            (document.path, document.modified, len(passages), problem),
        )
        await conn.execute("DELETE FROM passages WHERE path = %s", (document.path,))
        async with conn.cursor() as cursor, cursor.copy("COPY passages (path, n, text) FROM STDIN") as copy:
            for n, text in enumerate(passages, 1):
                await copy.write_row((document.path, n, text))


def documents_toolset() -> FunctionToolset[Deps]:
    async def search_documents(ctx: RunContext[Deps], query: str, folder: str | None = None) -> str:
        """Search inside documents (PDF, Office, Markdown, text) for words. Use only when
        find_files can't answer from names and dates. Returns the 5 best passages with the
        document's path and passage number; read more with read_document.

        Args:
            query: the words to look for; "quotes" for a phrase, -word to exclude.
            folder: part of the path to search within, e.g. "gdrive" or "Documents".
        """
        hits = await search(ctx.deps.pool, query, folder)
        if not hits:
            return "No document contains those words. Try other or fewer words."
        return "\n\n".join(f"{shown_path(h['path'])} (passage {h['n']} of {h['of']}):\n{h['snippet']}" for h in hits)

    async def read_document(ctx: RunContext[Deps], path: str, start: int = 1) -> str:
        """Read a document's text, about 3K tokens at a time, from passage `start`.
        Only documents in the user's folders and Drive can be read.

        Args:
            path: the document's path as find_files or search_documents showed it.
            start: the passage to start from (1 for the beginning).
        """
        return await read(ctx.deps.pool, path, start)

    return FunctionToolset([Tool(search_documents), Tool(read_document)])


async def search(pool: AsyncConnectionPool, query: str, folder: str | None = None) -> list[dict]:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT p.path, p.n, d.passages,"
            "  ts_headline('english', p.text, q, 'MaxFragments=2, MinWords=8, MaxWords=30, FragmentDelimiter=\" … \"')"
            " FROM passages p JOIN documents d USING (path), websearch_to_tsquery('english', %(q)s) q"
            " WHERE p.tsv @@ q AND (%(folder)s::text IS NULL OR lower(p.path) LIKE '%%' || lower(%(folder)s) || '%%')"
            " ORDER BY ts_rank_cd(p.tsv, q) DESC LIMIT %(limit)s",
            {"q": query, "folder": folder, "limit": SEARCH_RESULTS},
        )
        return [{"path": path, "n": n, "of": of, "snippet": " ".join(snippet.split())}
                for path, n, of, snippet in await cursor.fetchall()]


async def read(pool: AsyncConnectionPool, path: str, start: int = 1) -> str:
    full = str(HOME / path.removeprefix("~/")) if path.startswith("~/") else path
    async with pool.connection() as conn:
        cursor = await conn.execute("SELECT passages, problem FROM documents WHERE path = %s", (full,))
        found = await cursor.fetchone()
        if found is None:
            return "Not a document Kortex can read: use a path from find_files or search_documents."
        total, problem = found
        if problem:
            return f"No text from {path}: {problem}."
        cursor = await conn.execute(
            "SELECT n, text FROM passages WHERE path = %s AND n >= %s ORDER BY n LIMIT 40", (full, max(start, 1))
        )
        rows = await cursor.fetchall()
    taken, size = [], 0
    for n, text in rows:
        if taken and size + len(text) > READ_CHARS:
            break
        taken.append((n, text))
        size += len(text)
    if not taken:
        return f"{path} has {total} passages; start at 1 to {total}."
    last = taken[-1][0]
    header = f"{path}, passages {taken[0][0]}–{last} of {total}:\n\n"
    footer = f"\n\n[continues: read_document(start={last + 1})]" if last < total else ""
    return header + "\n\n".join(text for _, text in taken) + footer
