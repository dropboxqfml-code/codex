import os
from contextlib import closing

import pytest

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.gallery_storage import MIB, GalleryStorageAlert, gallery_storage
from image_monitor.recorded_save import image_folder


def test_storage_counts_local_files_once_across_searches_and_browsers(tmp_path):
    first, second, other = [
        SearchProfile.parse(DEFAULTS | changes)
        for changes in ({}, {"keyword": "other"}, {"kind": "minor"})
    ]
    root = tmp_path / "saved-images"
    folder = root / image_folder(first, "22", 1)
    folder.mkdir(parents=True)
    original = folder / "sample.png"
    original.write_bytes(b"abc")
    revision = "revision-" + "f" * 64
    (folder / revision).mkdir()
    (folder / revision / "sample.png").write_bytes(b"newer")
    # Another physical copy with identical content still takes up space.
    (folder / "copy.png").write_bytes(b"abc")
    os.link(original, folder / "alias.png")
    (folder / "unrecorded.png").write_bytes(b"outside the saved history")
    with closing(open_profiles(tmp_path / "db")) as db:
        for key, (profile, browser, relative) in enumerate(
            [
                (first, "chrome", "sample.png"),
                (first, "edge", "sample.png"),
                (second, "chrome", "sample.png"),
                (second, "edge", revision + "/sample.png"),
                (first, "chrome", "absent.png"),
                (first, "chrome", "../outside"),
                (first, "edge", "copy.png"),
                (second, "chrome", "alias.png"),
                (other, "edge", "another-gallery.png"),
            ]
        ):
            db.execute(
                "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
                (profile.identity(), "22", str(key), browser, 1, relative, "0" * 64),
            )
        db.commit()
        before = original.stat().st_mtime_ns
        report = gallery_storage(db, first, root)
        assert report["saved_records"] == 8
        assert report["recorded_paths"] == 6 and report["shared_search_paths"] == 1
        assert report["alias_paths"] == 1 and report["existing_files"] == 3
        assert report["existing_bytes"] == 11
        assert report["missing_paths"] == report["unreadable_paths"] == 1
        assert report["saved_files"] == report["list_pages"] == report["detail_pages"] == 0
        assert original.stat().st_mtime_ns == before and "11바이트" in summary_ko(report)


def test_empty_gallery_storage_does_not_create_a_save_directory(tmp_path):
    root = tmp_path / "saved-images"
    with closing(open_profiles(tmp_path / "db")) as db:
        report = gallery_storage(db, SearchProfile.parse(DEFAULTS), root)
    assert report["saved_records"] == report["existing_files"] == report["existing_bytes"] == 0
    assert not root.exists()


def test_alert_follows_gallery_across_restarts_and_can_be_cleared(tmp_path):
    db_path = tmp_path / "db"
    first = SearchProfile.parse(DEFAULTS)
    second = SearchProfile.parse(DEFAULTS | {"keyword": "second", "browser": "edge"})
    other = SearchProfile.parse(DEFAULTS | {"kind": "minor"})
    root = tmp_path / "images"
    folder = root / image_folder(first, "22", 1)
    folder.mkdir(parents=True)
    file = folder / "a.png"
    file.write_bytes(b"x" * MIB)
    with closing(open_profiles(db_path)) as db, db:
        db.execute(
            "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
            (first.identity(), "22", "key", "chrome", 1, "a.png", "0" * 64),
        )
        report = gallery_storage(db, first, root, update_alert=GalleryStorageAlert.parse("1"))
        assert (report["alert_mib"], report["alert_state"], report["alert_updated"]) == (
            1,
            "reached",
            True,
        )
        assert "1 MiB에 도달" in summary_ko(report)
    with closing(open_profiles(db_path)) as db:
        assert gallery_storage(db, other, root)["alert_state"] == "off"
        report = gallery_storage(db, second, root)
        assert (report["alert_mib"], report["alert_state"], report["alert_updated"]) == (
            1,
            "reached",
            False,
        )
        assert (
            gallery_storage(db, second, root, update_alert=GalleryStorageAlert(2))["alert_state"]
            == "below"
        )
        db.execute(
            "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
            (first.identity(), "22", "invalid", "chrome", 2, "../out", "0" * 64),
        )
        assert gallery_storage(db, first, root)["alert_state"] == "incomplete"
        assert (
            gallery_storage(db, first, root, update_alert=GalleryStorageAlert(1))["alert_state"]
            == "reached"
        )
        assert (
            gallery_storage(db, second, root, update_alert=GalleryStorageAlert.parse("0"))[
                "alert_state"
            ]
            == "off"
        )
    with closing(open_profiles(db_path)) as db:
        assert gallery_storage(db, first, root)["alert_mib"] == 0


@pytest.mark.parametrize("value", ["", "-1", "1.5", "x", "8796093022208"])
def test_invalid_alert_value_is_rejected(value):
    with pytest.raises(ValueError):
        GalleryStorageAlert.parse(value)


def test_storage_overview_groups_registered_galleries_and_preserves_alerts(tmp_path):
    from image_monitor.gallery_storage import storage_overview

    root = tmp_path / "images"
    profiles = [
        SearchProfile.parse(DEFAULTS | {"gallery": "privateid", **delta})
        for delta in ({}, {"keyword": "another"}, {"kind": "minor"}, {"kind": "mini"})
    ]
    with closing(open_profiles(tmp_path / "db")) as db:
        empty, labels = storage_overview(db, root)
        assert labels == [] and empty["galleries_checked"] == 0
        for profile in profiles:
            db.execute("INSERT INTO search_profiles VALUES(?,?)", (profile.identity(), "2026"))
        first, second, minor, mini = profiles
        for profile in (first, second, minor):
            db.execute(
                "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
                (profile.identity(), "10", "image", "chrome", 1, "p.png", "0" * 64),
            )
        folder = root / image_folder(first, "10", 1)
        folder.mkdir(parents=True)
        (folder / "p.png").write_bytes(b"x" * MIB)
        for profile in (first, minor):
            gallery_storage(db, profile, root, update_alert=GalleryStorageAlert(1))
        before = db.total_changes
        report, identities = storage_overview(db, root)
        assert db.total_changes == before
    assert identities == [(p.kind, p.gallery) for p in (first, minor, mini)]
    assert report["alert_counts"] == dict(reached=1, below=1, incomplete=0, off=1)
    assert report["galleries_checked"] == 3
    assert [row["existing_bytes"] for row in report["galleries"]] == [MIB, 0, 0]
    assert report["galleries"][1]["missing_paths"] == 1
    assert "privateid" not in str(report)
    assert not any(report[k] for k in ("saved_files", "list_pages", "detail_pages"))
