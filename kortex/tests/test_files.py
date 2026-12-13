"""The file catalogue: scanning folders and Drive, and finding files by name and metadata."""

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from daemon.config import KORTEX_DIR
from daemon.db import Database
from tools.files import DRIVE_MOUNT, entry, find, human_size, replace_root, scan_drive, scan_local, shown_path

pytestmark = pytest.mark.anyio

DAY = datetime(2026, 6, 19, 12, tzinfo=timezone.utc)


@pytest.fixture
async def pool(clean_db):
    db = Database(clean_db, KORTEX_DIR / "db" / "migrations")
    await db.open()
    await db.ready()
    yield db.pool
    await db.close()


def make(root: Path, relpath: str, size: int = 10) -> Path:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_a_folder_scan_skips_hidden_files_and_tooling_and_types_each_file(tmp_path):
    for relpath in ("Trips/Thailand Itinerary.docx", "Trips/beach.JPG", "notes.md", "app/main.py", "film.mkv",
                    "app/node_modules/lib/index.js", ".git/config", "Trips/.secret.md", "data.bin"):
        make(tmp_path, relpath)

    found = {e.relpath: (e.kind, e.ext) for e in scan_local(tmp_path)}

    assert found == {
        "Trips/Thailand Itinerary.docx": ("document", "docx"),
        "Trips/beach.JPG": ("image", "jpg"),
        "notes.md": ("document", "md"),
        "app/main.py": ("code", "py"),
        "film.mkv": ("video", "mkv"),
        "data.bin": ("other", "bin"),
    }


async def test_drive_is_listed_through_rclone_with_paths_in_the_mount():
    listing = [
        {"Path": "Thailand/plan.docx", "Name": "plan.docx", "Size": 2048, "ModTime": "2026-10-24T15:08:01.315Z"},
        {"Path": "Hong Kong + Vietnam.docx", "Name": "Hong Kong + Vietnam.docx", "Size": -1,
         "ModTime": "2026-10-24T15:08:01Z"},
        {"Path": ".trash/old.pdf", "Name": "old.pdf", "Size": 5, "ModTime": "2026-01-01T00:00:00Z"},
        {"Path": "Thailand/plan.docx", "Name": "plan.docx", "Size": 1024, "ModTime": "2025-01-01T00:00:00Z"},
    ]
    commands = []

    async def run(args):
        commands.append(list(args))
        return json.dumps(listing)

    entries = await scan_drive(run)

    assert commands == [["rclone", "lsjson", "-R", "--files-only", "gdrive:"]]
    assert [(e.path, e.size) for e in entries] == [
        (str(DRIVE_MOUNT / "Thailand/plan.docx"), 2048),
        (str(DRIVE_MOUNT / "Hong Kong + Vietnam.docx"), None),  # a Google Doc, exported on read
    ]  # the older same-named plan.docx is dropped, as the mount does


async def catalogue(pool, root: Path, files: dict[str, tuple[int, datetime]]) -> None:
    await replace_root(pool, root, [entry(root, root / rel, size, when) for rel, (size, when) in files.items()])


async def test_names_match_despite_typos_and_folder_names_count(pool, tmp_path):
    await catalogue(pool, tmp_path, {
        "Sri Lanka Itinerary.docx": (100, DAY),
        "Thailand/Thailand Photography Ideas.docx": (100, DAY),
        "Thailand/IMG_0001.jpg": (5_000_000, DAY),
        "Work/Lease agreement final.pdf": (100, DAY),
    })

    typo, _ = await find(pool, "itinery")
    in_folder, total = await find(pool, "thailand")
    photos, _ = await find(pool, "thailand", kind="image")

    assert [Path(r["path"]).name for r in typo] == ["Sri Lanka Itinerary.docx"]
    assert total == 2
    assert Path(in_folder[0]["path"]).name == "Thailand Photography Ideas.docx"  # name match ranks first
    assert [Path(r["path"]).name for r in photos] == ["IMG_0001.jpg"]


async def test_filters_by_type_extension_folder_date_and_size(pool, tmp_path):
    drive = tmp_path / "gdrive"
    await catalogue(pool, tmp_path / "Documents", {"report.pdf": (100, DAY), "old.pdf": (100, DAY.replace(year=2024))})
    await catalogue(pool, drive, {"scan.pdf": (3_000_000, DAY), "photo.png": (100, DAY)})

    async def names(**filters):
        return sorted(Path(r["path"]).name for r in (await find(pool, **filters))[0])

    assert await names(extension=".PDF") == ["old.pdf", "report.pdf", "scan.pdf"]
    assert await names(kind="document", folder="GDRIVE") == ["scan.pdf"]
    assert await names(modified_after=date(2026, 1, 1), extension="pdf") == ["report.pdf", "scan.pdf"]
    assert await names(modified_before=date(2025, 1, 1)) == ["old.pdf"]
    assert await names(larger_than_mb=1) == ["scan.pdf"]
    assert await names(name="nothing like it") == []


async def test_a_rescan_replaces_only_its_own_root(pool, tmp_path):
    await catalogue(pool, tmp_path / "a", {"keep.txt": (1, DAY)})
    await catalogue(pool, tmp_path / "b", {"gone.txt": (1, DAY)})

    await catalogue(pool, tmp_path / "b", {"new.txt": (1, DAY)})

    assert sorted(Path(r["path"]).name for r in (await find(pool))[0]) == ["keep.txt", "new.txt"]


async def test_results_are_capped_with_a_total(pool, tmp_path):
    await catalogue(pool, tmp_path, {f"photo{n}.jpg": (1, DAY) for n in range(30)})

    found, total = await find(pool, kind="image")

    assert (len(found), total) == (20, 30)


def test_paths_and_sizes_read_naturally():
    assert shown_path(str(Path.home() / "gdrive/a.pdf")) == "~/gdrive/a.pdf"
    assert shown_path("/srv/media/video/x.mkv") == "/srv/media/video/x.mkv"
    assert [human_size(s) for s in (None, 512, 2048, 5 * 1024**3)] == ["Google Doc", "512 B", "2.0 KB", "5.0 GB"]
