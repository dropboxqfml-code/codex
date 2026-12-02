import hashlib
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from test_name_trial import LocalPage
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles
from image_monitor.recorded_save import publish_response, recorded_filename, run_recorded_save


@pytest.mark.parametrize(
    ("text", "extension", "expected"),
    [
        ("한 글.JPEG", None, "한 글.JPEG"),
        ("그림", ".png", "그림.png"),
        ("그림", ".jpg", None),
        ("그림", None, None),
        ("x.php", ".png", None),
        ("../a.png", None, None),
        ("CON .png", None, None),
        ("file:bad.png", None, None),
        ("file.png.", None, None),
        ("x.exe", None, None),
    ],
)
def test_recorded_filename(text, extension, expected):
    assert recorded_filename(text, extension) == expected


def test_existing_response_requires_matching_bytes_dimensions_and_format(tmp_path):
    png = fixture_assets("trial")["/render-first.png"][1]
    folder = tmp_path / "post"
    folder.mkdir()
    for name in ("a.png", "a.jpg"):
        (folder / name).write_bytes(png + b"A")
    assert publish_response(tmp_path, "post", "a.png", png + b"A", 4, 3, {}) == "already_saved"
    assert publish_response(tmp_path, "post", "a.png", png + b"B", 4, 3, {}) == "save_name_conflict"
    assert (folder / "a.png").read_bytes() == png + b"A"
    assert publish_response(tmp_path, "post", "a.png", png + b"A", 5, 3, {}) == "reference_changed"
    assert (
        publish_response(tmp_path, "post", "a.jpg", png + b"A", 4, 3, {}) == "name_format_mismatch"
    )


def test_save_publication_preserves_conflict_and_checks_format(tmp_path):
    png = fixture_assets("trial")["/render-first.png"][1]
    assert publish_response(tmp_path, "post", "a.jpg", png, 4, 3, {}) == "name_format_mismatch"
    assert publish_response(tmp_path, "post", "a.png", png, 5, 3, {}) == "reference_changed"
    (tmp_path / "post").mkdir()
    target = tmp_path / "post" / "a.png"
    target.write_bytes(b"existing")
    assert publish_response(tmp_path, "post", "a.png", png, 4, 3, {}) == "save_name_conflict"
    assert target.read_bytes() == b"existing"


@pytest.mark.parametrize("revision", [False, True])
def test_generic_response_uses_previous_mismatching_native_name_once(browser, tmp_path, revision):
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Image Monitor test")
    image_path = "/render-first.png"
    png = assets[image_path][1]
    assets[image_path] = ("application/octet-stream", png)
    with serve_fixtures(assets) as (origin, hits), closing(open_profiles(tmp_path / "db")) as db:
        source = origin + image_path
        key = "urlsha256:" + hashlib.sha256(source.encode()).hexdigest()
        clock = datetime.now(UTC)

        def run():
            with browser.new_context(accept_downloads=False) as ctx:
                page = LocalPage(ctx.new_page(), url, origin)
                return run_recorded_save(db, profile, page, tmp_path, now=lambda: clock)

        assert run()["status"] == "no_name_reference" and not hits
        with db:
            db.execute(
                "INSERT INTO inspected_posts VALUES (?,?,?,?,?)",
                (scope, "17", "2026-11-14T10:20:30+09:00", "in_range", 1),
            )
            db.execute(
                "INSERT INTO search_body_images VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    scope,
                    "17",
                    key,
                    url,
                    1,
                    source,
                    4,
                    3,
                    clock.isoformat(),
                    "chrome",
                    "unconfirmed_response",
                    None,
                ),
            )
            db.execute(
                "INSERT INTO image_name_checks VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    scope,
                    "17",
                    key,
                    "chrome",
                    clock.isoformat(),
                    "원하는 이름.PNG",
                    None,
                    '{"display_path_stem":"render-first"}',
                    "different",
                ),
            )
        slot = tmp_path / "saved-images" / "normal-comic_new6" / "post-17" / "image-1"
        name = "원하는 이름.PNG"
        folder = slot
        if revision:
            digest = hashlib.sha256(png).hexdigest()
            folder = slot / ("revision-" + digest)
            slot.mkdir(parents=True)
            (slot / name).write_bytes(png + b"old")
            with db:
                db.execute(
                    "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
                    (scope, "17", key, "chrome", 1, f"revision-{digest}/{name}", digest),
                )
        report = run()
        assert report["status"] == "body_saved", report
        assert (
            report["saved_files"] == 1 and report["detail_pages"] == 1 and report["list_pages"] == 0
        )
        assert hits.count(image_path) == 1
        assert (folder / name).read_bytes() == png
        if revision:
            assert (slot / name).read_bytes() == png + b"old"
        else:
            assert list(slot.rglob("*.PNG")) == [folder / name]
        assert "원하는 이름" not in json.dumps(report, ensure_ascii=False)
        clock += timedelta(minutes=2)
        again = run()
        assert again["status"] == "already_saved" and again["saved_files"] == 0
        clock += timedelta(minutes=2)
        if revision:
            assets[image_path] = ("application/octet-stream", png + b"edited")
            assert run()["status"] == "reference_changed"
            assert (folder / name).read_bytes() == png
            assets[image_path] = ("application/octet-stream", png)
            clock += timedelta(minutes=2)
        with db:
            db.execute("UPDATE search_body_images SET width=5")
        assert run()["status"] == "reference_changed"
