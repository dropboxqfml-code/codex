import hashlib
import json
from contextlib import closing, contextmanager, nullcontext
from unittest.mock import MagicMock

import pytest
from test_configured_search import Clock
from test_name_trial import LocalPage
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import name_trial
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.native_ui import WindowsUI
from image_monitor.recorded_save import collect_images, compare_saved_file


def exercise_saved_name(tmp_path, monkeypatch, session, *, current_header=None):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    post = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Image Monitor test")
    data = assets["/render-first.png"][1]
    leaf = "render-first.png"
    with serve_fixtures(assets) as (origin, hits), closing(open_profiles(tmp_path / "db")) as db:
        source = origin + "/" + leaf
        key = "urlsha256:" + hashlib.sha256(source.encode()).hexdigest()
        image = dict(
            body_order=1, display_url=source, stable_key=key, natural_width=4, natural_height=3
        )
        outcomes = collect_images(
            profile, "17", [image], lambda _: (data, leaf), tmp_path, {"saved_files": 0}
        )
        assert outcomes == {key: "body_saved"}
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
                    post,
                    1,
                    source,
                    4,
                    3,
                    clock.now().isoformat(),
                    "chrome",
                    "header_name",
                    leaf,
                ),
            )
        assert name_trial.run_name_trial(db, profile, None, tmp_path, saved_file=True)[
            "status"
        ] == ("no_saved_reference")
        with db:
            db.execute(
                "INSERT INTO image_collection_results VALUES (?,?,?,?,?)",
                (scope, "17", key, "chrome", outcomes[key]),
            )

        @contextmanager
        def owned(*_):
            with session as (page, bind):
                if current_header:
                    page.route(
                        source,
                        lambda route: route.fulfill(
                            content_type="image/png",
                            body=data,
                            headers={"Content-Disposition": f'inline; filename="{current_header}"'},
                        ),
                    )
                yield LocalPage(page, post, origin), bind

        monkeypatch.setattr(name_trial, "reference_browser", owned)
        result = name_trial.run_name_trial(
            db, profile, None, tmp_path, saved_file=True, now=clock.now, sleep=clock.sleep
        )
        assert result["status"] == "saved_name_checked", result
        assert result["detail_pages"] == hits.count("/post") == 1
        assert result["list_pages"] == result["saved_files"] == 0
        current = (
            "unavailable"
            if current_header is None
            else ("match" if current_header == leaf else "different")
        )
        assert result["response_name_comparisons"] == {
            "recorded_to_disk": "match",
            "current_to_disk": current,
            "recorded_to_current": current,
        }
        assert leaf not in json.dumps(result) and "수집 당시" in summary_ko(result)
        assert db.execute("SELECT count(*) FROM image_name_checks").fetchone()[0] == 0
        files = [p for p in (tmp_path / "saved-images").rglob("*") if p.is_file()]
        assert len(files) == 1 and files[0].name == leaf and files[0].read_bytes() == data
        return result["saved_name_comparison"]


@pytest.mark.parametrize("header", [None, "render-first.png", "render-first.PNG"])
def test_compare_actual_collected_name_against_dialog(browser, tmp_path, monkeypatch, header):
    with browser.new_context() as ctx:
        page = ctx.new_page()
        page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
        ui = MagicMock(spec=WindowsUI)
        ui.read_image_name.return_value = "different.png"
        assert (
            exercise_saved_name(
                tmp_path, monkeypatch, nullcontext((page, lambda: ui)), current_header=header
            )
            == "different"
        )
        ui.read_image_name.assert_called_once()
        ui.save_dialog.assert_not_called()


@pytest.mark.parametrize(
    "suggested,expected",
    [
        ("사진.v2.PNG", "full_match"),
        ("사진.v2", "stem_match"),
        ("사진.v2.png", "different"),
    ],
)
def test_disk_comparison_requires_exact_bytes_and_one_image(tmp_path, suggested, expected):
    data = fixture_assets("trial")["/render-first.png"][1]
    path = tmp_path / "사진.v2.PNG"
    assert compare_saved_file(tmp_path, data, suggested)["status"] == "saved_file_missing"
    path.write_bytes(data)
    result = compare_saved_file(
        tmp_path, data, suggested, recorded_header=None, current_header=path.name
    )
    assert result["saved_name_comparison"] == expected
    assert result["response_name_comparisons"] == {
        "recorded_to_disk": "unavailable",
        "current_to_disk": "match",
        "recorded_to_current": "unavailable",
    }
    assert compare_saved_file(tmp_path, data + b"x", suggested) == {"status": "saved_bytes_changed"}
    (tmp_path / "second.png").write_bytes(data)
    assert compare_saved_file(tmp_path, data, suggested) == {"status": "saved_file_ambiguous"}
