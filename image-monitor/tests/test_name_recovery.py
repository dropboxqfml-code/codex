import hashlib
import re
from contextlib import closing, contextmanager, nullcontext
from unittest.mock import MagicMock

import pytest
from test_configured_search import Clock
from test_name_trial import LocalPage
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import name_recovery
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.native_ui import WindowsUI


def exercise_recovery(tmp_path, monkeypatch, session, names, *, conflict=False, cards=None):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Image Monitor test")
    if cards:
        mime, body = assets["/post"]

        def wrap_card(match):
            img = match[0]
            if cards == "mixed" and b'alt="Duplicate PNG"' in img:
                return img
            return (
                b'<a class="og-wrap" href="/another-post"><div class="og-img">'
                + img
                + b"</div></a>"
            )

        assets["/post"] = (
            mime,
            re.sub(rb'<img src="/render-(?:first[.]png|animation[.]gif)"[^>]*>', wrap_card, body),
        )
    with serve_fixtures(assets) as (origin, hits):

        @contextmanager
        def owned(driver, root, browser):
            with session as (page, bind):
                yield LocalPage(page, url, origin), bind

        monkeypatch.setattr(name_recovery, "reference_browser", owned)

        def run(db):
            return name_recovery.recover_names(
                db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
            )

        path = tmp_path / "db"
        with closing(open_profiles(path)) as db, db:
            db.execute(
                "INSERT INTO inspected_posts VALUES(?,?,?,?,?)",
                (scope, "17", "2026-11-14T10:20:30+09:00", "in_range", 3),
            )
            for order, leaf, w, h, outcome in [
                (1, "render-first.png", 4, 3, "name_unresolved"),
                (2, "render-photo.jpg", 8, 5, "body_saved"),
                (3, "render-animation.gif", 6, 4, "name_format_mismatch"),
            ]:
                source = origin + "/" + leaf
                key = "urlsha256:" + hashlib.sha256(source.encode()).hexdigest()
                db.execute(
                    "INSERT INTO search_body_images VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        scope,
                        "17",
                        key,
                        url,
                        order,
                        source,
                        w,
                        h,
                        clock.now().isoformat(),
                        "chrome",
                        "no_usable_name",
                        None,
                    ),
                )
                db.execute(
                    "INSERT INTO image_collection_results VALUES(?,?,?,?,?)",
                    (scope, "17", key, "chrome", outcome),
                )
        folder = tmp_path / "saved-images" / "normal-comic_new6" / "post-17"
        if conflict:
            (folder / "image-1").mkdir(parents=True)
            (folder / "image-1" / names[0]).write_bytes(b"keep")
        with closing(open_profiles(path)) as db:
            result = run(db)
            assert result["status"] == "recovery_checked", result
            assert result["detail_pages"] == 1 and result["list_pages"] == 0
            assert result["selected_images"] == 2
            if cards:
                if cards == "mixed":
                    assert result["recovery_counts"] == {
                        "excluded_link_preview": 1,
                        "body_saved": 1,
                    }
                    assert (folder / "image-4" / names[0]).read_bytes() == assets[
                        "/render-first.png"
                    ][1]
                    assert result["saved_files"] == 1
                else:
                    assert result["recovery_counts"] == {"excluded_link_preview": 2}
                    assert result["saved_files"] == 0
                    assert not folder.exists()
                assert result["remaining_name_holds"] == 0
                assert run(db)["status"] == "no_deferred_names"
                assert hits.count("/post") == 1
                return
            assert result["saved_files"] == (1 if conflict else 2)
            assert result["remaining_name_holds"] == int(conflict)
            assert summary_ko(result)
            assert hits.count("/post") == 1
        assert (folder / "image-1" / names[0]).read_bytes() == (
            b"keep" if conflict else assets["/render-first.png"][1]
        )
        assert (folder / "image-3" / names[1]).read_bytes() == assets["/render-animation.gif"][1]
        if conflict:
            assert result["recovery_counts"]["save_name_conflict"] == 1
        else:
            with closing(open_profiles(path)) as db:
                assert run(db)["status"] == "no_deferred_names"
            assert hits.count("/post") == 1


@pytest.mark.parametrize("conflict", [False, True])
def test_recover_recorded_holds(browser, tmp_path, monkeypatch, conflict):
    with browser.new_context() as ctx:
        page = ctx.new_page()
        page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
        ui = MagicMock(spec=WindowsUI)
        names = ["우클릭 이름.PNG", "움직임.GIF"]
        ui.read_image_name.side_effect = names
        exercise_recovery(
            tmp_path, monkeypatch, nullcontext((page, lambda: ui)), names, conflict=conflict
        )
        assert ui.read_image_name.call_count == 2
        ui.save_dialog.assert_not_called()


def test_all_held_link_cards_retired_before_native_binding(browser, tmp_path, monkeypatch):
    with browser.new_context() as ctx:
        bind = MagicMock(side_effect=AssertionError("Unexpected native interaction"))
        exercise_recovery(
            tmp_path, monkeypatch, nullcontext((ctx.new_page(), bind)), [], cards="all"
        )
        bind.assert_not_called()


def test_recover_regular_copy_of_card_thumbnail(browser, tmp_path, monkeypatch):
    with browser.new_context() as ctx:
        page = ctx.new_page()
        page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
        ui = MagicMock(spec=WindowsUI)
        names = ["본문 사진.PNG"]
        ui.read_image_name.side_effect = names
        exercise_recovery(
            tmp_path, monkeypatch, nullcontext((page, lambda: ui)), names, cards="mixed"
        )
        ui.read_image_name.assert_called_once()
