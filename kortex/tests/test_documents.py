"""Text from documents: extraction per type, the background worker, search and reading."""

import io
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import openpyxl
import pytest

from daemon.config import KORTEX_DIR
from daemon.db import Database
from tools.documents import Library, Unreadable, extract_text, read, search, split_passages
from tools.files import DRIVE_MOUNT, entry, replace_root

pytestmark = pytest.mark.anyio

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"


def zipped(members: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def docx(*paragraphs: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    return zipped({"word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'})


def pptx(slides: dict[int, str]) -> bytes:
    return zipped({
        f"ppt/slides/slide{n}.xml": f'<p:sld xmlns:p="p" xmlns:a="{A}"><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>'
        for n, text in slides.items()
    })


def odt(*paragraphs: str) -> bytes:
    body = "".join(f"<text:p>{p}</text:p>" for p in paragraphs)
    return zipped({"content.xml": f'<office:document-content xmlns:office="o" xmlns:text="{TEXT_NS}">'
                                  f"<office:body>{body}</office:body></office:document-content>"})


def xlsx(rows: list[list]) -> bytes:
    workbook = openpyxl.Workbook()
    workbook.active.title = "Lifts"
    for row in rows:
        workbook.active.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def pdf(text: str) -> bytes:
    """A one-page PDF with `text` in Helvetica."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (n, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def test_each_document_type_gives_its_text_in_order():
    assert extract_text(docx("Lease term: 11 months", "Rent: 25,000"), "docx") == "Lease term: 11 months\nRent: 25,000"
    assert extract_text(pptx({10: "Last slide", 2: "Second slide"}), "pptx") == "Second slide\nLast slide"
    assert extract_text(odt("Dear committee,", "I recommend Saif."), "odt") == "Dear committee,\nI recommend Saif."
    assert extract_text(xlsx([["Lift", "Kg"], ["Squat", 100]]), "xlsx") == "## Lifts\nLift | Kg\nSquat | 100"
    assert "Visa approved for Hanoi" in extract_text(pdf("Visa approved for Hanoi"), "pdf")
    assert extract_text("# Notes\nbody".encode(), "md") == "# Notes\nbody"
    assert extract_text(rb"{\rtf1\ansi Hello\par World}", "rtf").split() == ["Hello", "World"]


def test_files_that_cant_give_text_say_why():
    with pytest.raises(Unreadable, match="not a valid Office"):
        extract_text(b"\0" * 100, "odt")  # what the damaged Drive file holds
    with pytest.raises(Unreadable, match=r"\.doc files"):
        extract_text(b"old binary Word", "doc")
    with pytest.raises(Unreadable, match="not a valid PDF"):
        extract_text(b"%PDF-1.4 truncated", "pdf")


async def test_a_file_of_zero_bytes_is_reported_as_damaged(pool, tmp_path):
    (tmp_path / "certificate.pdf").write_bytes(b"\0" * 4096)  # what some Drive files hold
    await catalogue(pool, tmp_path)

    await Library(download=no_drive).extract_pending(pool)

    assert "damaged where it's stored" in await read(pool, str(tmp_path / "certificate.pdf"))


def test_text_splits_into_passages_at_line_ends():
    lines = [f"line {n} " + "word " * 40 for n in range(20)]

    passages = split_passages("\n".join(lines), size=500)

    assert all(len(p) <= 500 for p in passages)
    assert passages[0].startswith("line 0") and "line 1 " in passages[0]
    assert "".join(passages).count("line ") == 20
    assert split_passages("x " * 2000, size=500)[0] == ("x " * 250).strip()  # one long line is cut at spaces


@pytest.fixture
async def pool(clean_db):
    db = Database(clean_db, KORTEX_DIR / "db" / "migrations")
    await db.open()
    await db.ready()
    yield db.pool
    await db.close()


async def catalogue(pool, root: Path) -> None:
    """Catalogue every file under root as it stands."""
    entries = [
        entry(root, path, path.stat().st_size, datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))
        for path in root.rglob("*") if path.is_file()
    ]
    await replace_root(pool, root, entries)


async def no_drive(relpath: str) -> bytes:
    raise AssertionError("no Drive files here")


async def test_only_documents_are_extracted_once_and_again_when_changed(pool, tmp_path):
    (tmp_path / "lease.docx").write_bytes(docx("The lease ends in March 2027."))
    (tmp_path / "beach.jpg").write_bytes(b"jpeg bytes")
    (tmp_path / "scan.pdf").write_bytes(pdf(""))  # no text layer
    await catalogue(pool, tmp_path)
    library = Library(download=no_drive)

    assert await library.extract_pending(pool) == 2  # the docx and the pdf, not the image
    assert await library.extract_pending(pool) == 0  # nothing changed

    lease = tmp_path / "lease.docx"
    lease.write_bytes(docx("The lease ends in June 2027."))
    os.utime(lease, (1_900_000_000, 1_900_000_000))
    await catalogue(pool, tmp_path)
    assert await library.extract_pending(pool) == 1
    [hit] = await search(pool, "lease ends")
    assert "June" in hit["snippet"]

    assert "no text found" in await read(pool, str(tmp_path / "scan.pdf"))

    lease.unlink()
    await catalogue(pool, tmp_path)
    await library.extract_pending(pool)
    assert await search(pool, "lease") == []


async def test_drive_documents_are_downloaded_not_read_through_the_mount(pool):
    asked = []

    async def download(relpath: str) -> bytes:
        asked.append(relpath)
        return docx("Hanoi day 1: Old Quarter food walk.")

    when = datetime(2026, 10, 27, tzinfo=timezone.utc)
    await replace_root(pool, DRIVE_MOUNT, [entry(DRIVE_MOUNT, DRIVE_MOUNT / "Trips/Vietnam.docx", None, when)])

    await Library(download=download).extract_pending(pool)

    assert asked == ["Trips/Vietnam.docx"]
    [hit] = await search(pool, "old quarter", folder="gdrive")
    assert hit["path"] == str(DRIVE_MOUNT / "Trips/Vietnam.docx")


async def test_reading_goes_a_part_at_a_time_and_only_for_documents(pool, tmp_path):
    paragraphs = [f"Paragraph {n}. " + "Itinerary detail " * 60 for n in range(1, 41)]
    (tmp_path / "plan.docx").write_bytes(docx(*paragraphs))
    (tmp_path / "photo.jpg").write_bytes(b"jpeg")
    await catalogue(pool, tmp_path)
    await Library(download=no_drive).extract_pending(pool)

    first = await read(pool, str(tmp_path / "plan.docx"))
    later = await read(pool, str(tmp_path / "plan.docx"), start=12)

    assert first.startswith(f"{tmp_path / 'plan.docx'}, passages 1–")
    assert len(first) < 14_000 and "[continues: read_document(start=" in first
    assert "Paragraph 12." in later.split("\n\n", 1)[1][:40]
    assert (await read(pool, str(tmp_path / "photo.jpg"))).startswith("Not a document")
    assert (await read(pool, "/etc/passwd")).startswith("Not a document")


async def test_search_ranks_passages_and_filters_by_folder(pool, tmp_path):
    (tmp_path / "Work").mkdir()
    (tmp_path / "Work/contract.docx").write_bytes(docx("Notice period is two months.", "Salary is paid monthly."))
    (tmp_path / "notes.md").write_text("Remember the notice for the flat.")
    await catalogue(pool, tmp_path)
    await Library(download=no_drive).extract_pending(pool)

    everywhere = await search(pool, "notice period")
    in_work = await search(pool, "notice", folder="work")

    assert everywhere[0]["path"].endswith("contract.docx")
    assert [Path(h["path"]).name for h in in_work] == ["contract.docx"]
    assert await search(pool, '"salary is paid weekly"') == []
