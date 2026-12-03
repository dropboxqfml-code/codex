"""Bounded multi-post recovery through the normal collector with loopback images."""

import hashlib
import json
import os
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from itertools import pairwise
from unittest.mock import MagicMock

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser
from test_windows_candidate_save import CandidatePageView
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import PUBLIC_VERSION, name_recovery
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.native_ui import NativeDesktopUnavailable, WindowsUI

POSTS = ["17", "18", "19", "20"]
IMAGES = [
    (1, "render-first.png", 4, 3),
    (2, "render-photo.jpg", 8, 5),
    (3, "render-animation.gif", 6, 4),
    (1, "render-first.png", 4, 3),
]


def exercise_batch(tmp_path, monkeypatch, open_browser, case):
    profile = SearchProfile.parse(DEFAULTS)
    other_profile = SearchProfile.parse(DEFAULTS | {"keyword": "두 번째 검색어"})
    clock = Clock()
    db_path = tmp_path / "test.sqlite"
    assets = fixture_assets("여러 글 저장명 복구 시험")
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    visits = []
    clicks = []
    sessions = 0
    for post in POSTS:
        assets["/post-" + post] = assets["/post"]
    with serve_fixtures(assets) as (origin, _), closing(open_profiles(db_path)) as seed:
        with seed:
            for search in [profile, other_profile] if case == "overlap" else [profile]:
                scope = search.identity()
                for post, (order, leaf, width, height) in zip(POSTS, IMAGES, strict=True):
                    if search == other_profile and post not in {"17", "20"}:
                        continue
                    source = origin + "/" + leaf
                    key = "urlsha256:" + hashlib.sha256(source.encode()).hexdigest()
                    seed.execute(
                        "INSERT INTO inspected_posts VALUES(?,?,?,?,?)",
                        (scope, post, "2026-11-14T10:20:30+09:00", "in_range", 3),
                    )
                    seed.execute(
                        "INSERT INTO search_body_images VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            scope,
                            post,
                            key,
                            prefix + post,
                            order,
                            source,
                            width,
                            height,
                            clock.now().isoformat(),
                            "chrome",
                            "no_usable_name",
                            None,
                        ),
                    )
                    seed.execute(
                        "INSERT INTO image_collection_results VALUES(?,?,?,?,?,NULL)",
                        (scope, post, key, "chrome", "name_unresolved"),
                    )
            if case == "unresolved":
                seed.execute("UPDATE search_body_images SET width=99 WHERE post='17'")

        class LocalPosts(CandidatePageView):
            def goto(self, url, **kwargs):
                post = url.removeprefix(prefix)
                assert post in POSTS
                visits.append((post, clock.now()))
                if case == "deleted" and post == "18":
                    return self._page.goto(url, **kwargs)  # Fulfilled by the fixture route.
                response = self._page.goto(origin + "/post-" + post, **kwargs)
                if case == "repeat_image_wait":
                    self._page.wait_for_load_state("load")
                return response

            @property
            def url(self):
                post = self._page.url.removeprefix(origin + "/post-")
                assert post in POSTS
                return prefix + post

        @contextmanager
        def session(*args):
            nonlocal sessions
            sessions += 1
            with open_browser(*args) as (page, bind):
                page.expose_function("recordBatchClick", lambda path: clicks.append(path))
                page.add_init_script("""document.addEventListener('contextmenu', e => {
                    if (e.isTrusted && e.target.closest('.write_div img'))
                        window.recordBatchClick(location.pathname);
                }, true)""")
                if case == "deleted":
                    page.route(prefix + "18", lambda r: r.fulfill(status=410, body="gone"))
                if case == "repeat_image_wait" and sessions in (1, 3):

                    def fail_second_image(route):
                        if visits[-1][0] != "18":
                            route.continue_()
                            return
                        headers = {"Retry-After": "600"} if sessions == 1 else {}
                        route.fulfill(status=503, headers=headers, body="wait")

                    page.route(origin + "/render-photo.jpg", fail_second_image)
                if case in {"server_wait", "document503"} and sessions == 1:
                    page.route(
                        origin + "/post-18",
                        lambda route: route.fulfill(
                            status=503 if case == "document503" else 429,
                            headers={} if case == "document503" else {"Retry-After": "600"},
                            body="wait",
                        ),
                    )

                def bind_post():
                    if case == "locked" and sessions == 1 and visits[-1][0] == "18":
                        raise NativeDesktopUnavailable("fixture lock")
                    return bind()

                yield LocalPosts(page), bind_post

        monkeypatch.setattr(name_recovery, "reference_browser", session)

        def run(search=profile):
            with closing(open_profiles(db_path)) as db:
                return name_recovery.recover_names(
                    db, search, None, tmp_path, batch=True, now=clock.now, sleep=clock.sleep
                )

        def fingerprint(post):
            order, leaf, *_ = IMAGES[POSTS.index(post)]
            folder = (
                tmp_path / "saved-images" / "normal-comic_new6" / f"post-{post}" / f"image-{order}"
            )
            (file,) = folder.iterdir()
            assert file.name == leaf
            digest = hashlib.sha256(file.read_bytes()).hexdigest()
            assert digest == hashlib.sha256(assets["/" + leaf][1]).hexdigest()
            return file.name, digest, file.stat().st_mtime_ns

        first = run()
        print(
            json.dumps(
                {"version": PUBLIC_VERSION, "case": case, "first": first}, ensure_ascii=False
            )
        )
        assert sessions == 1
        selected = [row["post"] for row in first["batch_posts"]]
        assert selected == [post for post, _ in visits]
        if case == "partial_names":
            assert selected == POSTS[:3] and first["status"] == "recovery_batch_checked"
            assert first["observed_recovery_stems"] == 2
            assert first["saved_files"] == 1 and first["remaining_name_holds"] == 3
            assert "확장자 미확인 이름 2건" in summary_ko(first)
            saved = fingerprint("19")
            after = run()
            assert after["saved_files"] == 3 and after["remaining_name_holds"] == 0
            assert not after.get("observed_recovery_stems") and fingerprint("19") == saved
            return
        if case in {"server_wait", "repeat_image_wait", "document503"}:
            assert selected == POSTS[:2] and first["status"] == "server_wait"
            assert first["saved_files"] == 1 and first["remaining_name_holds"] == 3
            if case != "repeat_image_wait":
                assert "image_http_status" not in first
                assert first["http_status"] == (503 if case == "document503" else 429)
            else:
                assert first["image_http_status"] == 503
            delay = 60 if case == "document503" else 600
            due = datetime.fromisoformat(first["next_request_kst"])
            assert due == clock.now() + timedelta(seconds=delay)
            if case == "document503":
                clock.sleep(59)
            else:
                assert run()["status"] == "waiting" and len(visits) == 2
                clock.sleep(600)
            if case == "repeat_image_wait":
                original = fingerprint("17")
                again = run()
                assert [post for post, _ in visits] == ["17", "18", "18"]
                assert again["status"] == "server_wait" and again["image_http_status"] == 503
                assert again["saved_files"] == 0 and again["remaining_name_holds"] == 3
                assert visits[-1][1] == due
                due = datetime.fromisoformat(again["next_request_kst"])
                assert due == clock.now() + timedelta(seconds=60)
                assert fingerprint("17") == original
                clock.sleep(59)
        elif case == "locked":
            assert selected == POSTS[:2] and first["status"] == "recovery_focus_interrupted"
            assert first["saved_files"] == 1 and first["remaining_name_holds"] == 3
            assert first["focus_stop_post"] == "18"
        else:
            assert selected == POSTS[:3] and first["status"] == "recovery_batch_checked", first
            assert "3개 글" in summary_ko(first)
            assert first["saved_files"] == (2 if case in {"unresolved", "deleted"} else 3)
            if case == "deleted":
                assert first["unavailable_posts"] == 1
                assert first["batch_posts"][1]["status"] == "recovery_post_unavailable"
            if case == "unresolved":
                assert first["recovery_counts"]["reference_changed"] == 1
        saved = {
            row["post"]: fingerprint(row["post"])
            for row in first["batch_posts"]
            if row["saved_files"]
        }
        assert first["remaining_name_holds"] == 4 - len(saved) - int(case == "deleted")
        after = run(other_profile if case == "overlap" else profile)
        if case in {"server_wait", "repeat_image_wait", "document503"}:
            assert visits[-3] == ("18", due)
            assert [row["post"] for row in after["batch_posts"]] == ["18", "19", "20"]
            print(json.dumps({"probe_case": case, "post_visits": [post for post, _ in visits]}))
        if case == "overlap":
            assert first["linked_name_holds"] == after["linked_name_holds"] == 1
            assert [row["post"] for row in after["batch_posts"]] == ["20"]
            assert "보류 기록 1건" in summary_ko(first)
            with closing(open_profiles(db_path)) as db:
                rows = db.execute(
                    """SELECT scope,post,outcome FROM image_collection_results
                       WHERE post IN ('17','20')"""
                ).fetchall()
            assert set(rows) == {
                (profile.identity(), "17", "body_saved"),
                (other_profile.identity(), "17", "already_saved"),
                (profile.identity(), "20", "already_saved"),
                (other_profile.identity(), "20", "body_saved"),
            }
            assert run(other_profile)["status"] == "no_deferred_names"
            print(json.dumps({"shared_posts": ["17", "20"], "discovery_records": len(rows)}))
        print(json.dumps({"second": after, "right_clicks": clicks}, ensure_ascii=False))
        assert after["status"] == "recovery_batch_checked"
        assert all(fingerprint(post) == state for post, state in saved.items())
        assert all((b[1] - a[1]).total_seconds() >= 60 for a, b in pairwise(visits))
        if case == "unresolved":
            assert [row["post"] for row in after["batch_posts"]] == ["20", "17"]
            assert after["remaining_name_holds"] == 1 and after["saved_files"] == 1
        else:
            assert after["remaining_name_holds"] == 0
            assert after["saved_files"] == 4 - len(saved) - int(case == "deleted")
            assert run()["status"] == "no_deferred_names"
            for post in POSTS:
                if case != "deleted" or post != "18":
                    fingerprint(post)
        expected = [
            "/post-" + post
            for post in POSTS
            if (case, post) not in {("unresolved", "17"), ("deleted", "18")}
        ]
        assert sorted(clicks) == sorted(expected)


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "unresolved",
        "server_wait",
        "repeat_image_wait",
        "document503",
        "deleted",
        "locked",
        "overlap",
        "partial_names",
    ],
)
def test_batch_name_recovery(browser, tmp_path, monkeypatch, case):
    hidden = set(POSTS[:2]) if case == "partial_names" else set()

    @contextmanager
    def open_browser(*_):
        with browser.new_context() as ctx:
            page = ctx.new_page()
            page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
            ui = MagicMock(spec=WindowsUI)

            def dialog_name():
                post = page.url.split("-")[-1]
                leaf = IMAGES[POSTS.index(post)][1]
                if post in hidden:
                    hidden.remove(post)
                    return leaf.rsplit(".", 1)[0]
                return leaf

            ui.read_image_name.side_effect = dialog_name
            yield page, lambda: ui

    exercise_batch(tmp_path, monkeypatch, open_browser, case)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("IMAGE_MONITOR_BATCH_NAME_TRIAL") != "1",
    reason="Requires dedicated Windows Chrome and real native menus",
)
def test_windows_batch_name_recovery(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        original = name_recovery.reference_browser

        def open_browser(_, root, kind):
            return original(driver, root, kind)

        exercise_batch(tmp_path, monkeypatch, open_browser, "overlap")
