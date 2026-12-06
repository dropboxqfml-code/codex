import os
from contextlib import closing

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.gallery_storage import gallery_storage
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
