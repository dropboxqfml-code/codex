import hashlib
import json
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


@pytest.mark.parametrize("first", ["404", "410", "notice", "two_missing", "redirect", "429"])
def test_recover_names_after_missing_post(browser, tmp_path, monkeypatch, first):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    host = "https://gall.dcinside.com"
    prefix = host + "/board/view/?id=comic_new6&no="
    assets = fixture_assets("Name recovery")
    source = host + "/render-first.png"
    key = "urlsha256:" + hashlib.sha256(source.encode()).hexdigest()
    path = tmp_path / "db"
    posts = ["17", "18", "19"] if first == "two_missing" else ["17", "18"]
    with closing(open_profiles(path)) as db, db:
        for post in posts:
            db.execute(
                "INSERT INTO inspected_posts VALUES(?,?,?,?,?)",
                (scope, post, "2026-11-14T10:20:30+09:00", "in_range", 2),
            )
            db.execute(
                "INSERT INTO search_body_images VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    scope,
                    post,
                    key,
                    prefix + post,
                    1,
                    source,
                    4,
                    3,
                    clock.now().isoformat(),
                    "chrome",
                    "no_usable_name",
                    None,
                ),
            )
            db.execute(
                "INSERT INTO image_collection_results VALUES(?,?,?,?,?)",
                (scope, post, key, "chrome", "name_unresolved"),
            )
        db.execute(
            "INSERT INTO image_collection_results VALUES(?,?,?,?,?)",
            (scope, "17", "completed-image", "chrome", "body_saved"),
        )
    saved = tmp_path / "saved-images" / "normal-comic_new6" / "post-17" / "image-2" / "원본.jpg"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(assets["/render-photo.jpg"][1])
    saved_time = saved.stat().st_mtime_ns
    visits = []
    ui = MagicMock(spec=WindowsUI)
    ui.read_image_name.return_value = "복구.PNG"
    with serve_fixtures({}) as (origin, _), browser.new_context() as ctx:

        def serve(route):
            url = route.request.url
            if url.startswith(prefix):
                post = url.removeprefix(prefix)
                visits.append((post, clock.now()))
                if post == "17" or (post == "18" and first == "two_missing"):
                    if first == "notice":
                        route.fulfill(
                            content_type="text/html; charset=utf-8",
                            body="<main><p role='alert'>삭제된 게시물입니다.</p></main>",
                        )
                    elif first == "redirect":
                        route.fulfill(
                            status=302, headers={"Location": origin + "/missing"}, body=""
                        )
                    elif first == "429":
                        route.fulfill(
                            status=429,
                            headers={"Retry-After": "600"},
                            content_type="text/html",
                            body="wait",
                        )
                    else:
                        route.fulfill(status=410 if first == "410" else 404, body="gone")
                else:
                    mime, html = assets["/post"]
                    route.fulfill(
                        content_type=mime,
                        body=html.replace(
                            b'<div class="write_div">',
                            '<div class="write_div">삭제된 게시물입니다.'.encode(),
                        ),
                    )
            elif url.removeprefix(host) in assets:
                mime, data = assets[url.removeprefix(host)]
                route.fulfill(content_type=mime, body=data)
            else:
                route.abort()

        ctx.route("https://**/*", serve)
        page = ctx.new_page()
        page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
        bind = MagicMock(return_value=ui)
        monkeypatch.setattr(
            name_recovery, "reference_browser", lambda *_: nullcontext((page, bind))
        )

        def run():
            with closing(open_profiles(path)) as db:
                return name_recovery.recover_names(
                    db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
                )

        result = run()
        if first in {"redirect", "429"}:
            assert result["status"] == ("http_error" if first == "redirect" else "server_wait")
            assert result["unavailable_posts"] == 0 and result["remaining_name_holds"] == 2
            assert [post for post, _ in visits] == ["17"]
            if first == "429":
                assert run()["status"] == "waiting" and len(visits) == 1
            bind.assert_not_called()
        else:
            missing = 2 if first == "two_missing" else 1
            assert (
                result["unavailable_posts"]
                == result["recovery_counts"]["post_unavailable"]
                == missing
            )
            assert [post for post, _ in visits] == ["17", "18"]
            assert (visits[1][1] - visits[0][1]).total_seconds() >= 60
            assert f"원문을 열 수 없는 글 {missing}건" in summary_ko(result)
            if first == "two_missing":
                assert (
                    result["status"] == "recovery_post_unavailable"
                    and result["remaining_name_holds"] == 1
                )
                bind.assert_not_called()
                assert run()["saved_files"] == 1 and visits[-1][0] == "19"
            else:
                assert (
                    result["status"] == "recovery_checked" and result["remaining_name_holds"] == 0
                )
                assert result["saved_files"] == 1
                recovered = saved.parents[2] / "post-18" / "image-1" / "복구.PNG"
                assert recovered.read_bytes() == assets["/render-first.png"][1]
            bind.assert_called_once()
            total = len(visits)
            assert run()["status"] == "no_deferred_names" and len(visits) == total
        with closing(open_profiles(path)) as db:
            outcomes = dict(
                db.execute(
                    "SELECT stable_key,outcome FROM image_collection_results WHERE post='17'"
                )
            )
            expected = "name_unresolved" if first in {"redirect", "429"} else "post_unavailable"
            assert outcomes == {key: expected, "completed-image": "body_saved"}
    assert (
        saved.stat().st_mtime_ns == saved_time
        and saved.read_bytes() == assets["/render-photo.jpg"][1]
    )
    print(
        json.dumps(
            {
                "missing_post_case": first,
                "status": result["status"],
                "unavailable_posts": result["unavailable_posts"],
                "saved_files": result["saved_files"],
                "remaining_name_holds": result["remaining_name_holds"],
            }
        )
    )
