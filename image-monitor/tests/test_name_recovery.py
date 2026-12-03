import errno
import hashlib
import json
import re
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from test_configured_search import Clock
from test_name_trial import LocalPage
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import name_recovery
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.native_ui import WindowsUI


def seed_name_holds(db, origin, scope, url, clock, middle, *, post="17"):
    db.execute(
        "INSERT INTO inspected_posts VALUES(?,?,?,?,?)",
        (scope, post, "2026-11-14T10:20:30+09:00", "in_range", 3),
    )
    for order, leaf, w, h, outcome in [
        (1, "render-first.png", 4, 3, "name_unresolved"),
        (2, "render-photo.jpg", 8, 5, middle),
        (3, "render-animation.gif", 6, 4, "name_format_mismatch"),
    ]:
        source = origin + "/" + leaf
        key = "urlsha256:" + hashlib.sha256(source.encode()).hexdigest()
        db.execute(
            "INSERT INTO search_body_images VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                scope,
                post,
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
            "INSERT INTO image_collection_results VALUES(?,?,?,?,?,NULL)",
            (scope, post, key, "chrome", outcome),
        )


@pytest.mark.parametrize(
    ("table", "change"),
    [
        ("search_body_images", "post_url=post_url || '1'"),
        ("search_body_images", "display_url=display_url || '1'"),
        ("search_body_images", "stable_key=stable_key || '-other'"),
        ("search_body_images", "body_order=99"),
        ("search_body_images", "width=99"),
        ("search_body_images", "height=99"),
        ("search_body_images", "browser='edge'"),
        ("inspected_posts", "published='2026-11-15T10:20:30+09:00'"),
        ("inspected_posts", "decision='out_of_range'"),
        ("image_collection_results", "outcome='post_unavailable'"),
    ],
)
def test_different_evidence_preserves_other_discovery(tmp_path, table, change):
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    with closing(open_profiles(tmp_path / "db")) as db, db:
        for scope in ("first", "second"):
            seed_name_holds(db, "https://images.example", scope, url, Clock(), "body_saved")
        target = db.execute(
            """SELECT post,post_url,stable_key,display_url,width,height,published
               FROM search_body_images JOIN inspected_posts USING(scope,post)
               WHERE scope='first' AND body_order=1"""
        ).fetchone()
        db.execute(f"UPDATE {table} SET {change} WHERE scope='second'")
        if change.startswith(("browser=", "stable_key=")):
            db.execute(f"UPDATE image_collection_results SET {change} WHERE scope='second'")
        query = "SELECT * FROM image_collection_results WHERE scope='second' ORDER BY stable_key"
        before = db.execute(query).fetchall()
        linked = name_recovery._finish_hold(
            db, ("first", "chrome"), target, 1, 1, "body_saved", ("x.png", "test-digest")
        )
        assert linked == 0
        assert db.execute(query).fetchall() == before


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
            seed_name_holds(db, origin, scope, url, clock, "body_saved")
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
                "INSERT INTO image_collection_results VALUES(?,?,?,?,?,NULL)",
                (scope, post, key, "chrome", "name_unresolved"),
            )
        db.execute(
            "INSERT INTO image_collection_results VALUES(?,?,?,?,?,NULL)",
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


@pytest.mark.parametrize("fault", ["image_file", "sqlite_full"])
def test_name_recovery_stops_and_resumes_on_full_storage(browser, tmp_path, monkeypatch, fault):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Storage recovery")
    names = ["산.PNG", "사진.jpg", "움직임.GIF"]
    path = tmp_path / "db"
    with serve_fixtures(assets) as (origin, hits):
        ui = MagicMock(spec=WindowsUI)
        ui.read_image_name.side_effect = [names[0], names[1], names[1], names[2]]

        @contextmanager
        def session(*args):
            with browser.new_context() as context:
                page = context.new_page()
                page.add_init_script(
                    "document.addEventListener('contextmenu', e=>e.preventDefault())"
                )
                yield LocalPage(page, url, origin), lambda: ui

        monkeypatch.setattr(name_recovery, "reference_browser", session)

        def run(db):
            return name_recovery.recover_names(
                db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
            )

        write = Path.write_bytes
        attempts = 0

        def write_partial(target, data):
            nonlocal attempts
            if target.name == "body-image":
                attempts += 1
                if attempts == 2:
                    write(target, data[:8])
                    raise OSError(errno.ENOSPC, "simulated full image disk")
            return write(target, data)

        with closing(open_profiles(path)) as db:
            with db:
                seed_name_holds(db, origin, profile.identity(), url, clock, "name_unresolved")
            if fault == "sqlite_full":
                db.executescript("""
                    CREATE TABLE test_padding (value BLOB);
                    CREATE TRIGGER test_full BEFORE UPDATE ON image_collection_results
                    WHEN NEW.outcome='body_saved' AND EXISTS (
                        SELECT 1 FROM search_body_images
                        WHERE stable_key=NEW.stable_key AND body_order=2)
                    BEGIN INSERT INTO test_padding VALUES(zeroblob(2097152)); END;
                """)
                (pages,) = db.execute("PRAGMA page_count").fetchone()
                db.execute(f"PRAGMA max_page_count={pages + 1}")
            with (
                patch.object(Path, "write_bytes", write_partial)
                if fault == "image_file"
                else nullcontext()
            ):
                first = run(db)
            assert first["status"] == "disk_full", first
            assert first["remaining_name_holds"] == 2 and first["storage_stop_image_order"] == 2
            assert first["storage_unattempted_images"] == 1 and ui.read_image_name.call_count == 2
            assert first["recovery_counts"] == {"body_saved": 1, "disk_full": 1}
            assert "보류 이미지 저장명 복구" in summary_ko(first)
            if fault == "sqlite_full":
                assert first["storage_checkpoint_error"] == "SQLITE_FULL"
            assert not list((tmp_path / "saved-images").rglob("body-image"))
        folder = tmp_path / "saved-images" / "normal-comic_new6" / "post-17"
        files = [folder / f"image-{i}" / name for i, name in enumerate(names, 1)]
        saved = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files if p.exists()}
        assert len(saved) == first["saved_files"] == (2 if fault == "sqlite_full" else 1)
        with closing(open_profiles(path)) as db:
            if fault == "sqlite_full":
                db.execute("DROP TRIGGER test_full")
            after = run(db)
            assert after["status"] == "recovery_checked" and after["remaining_name_holds"] == 0
            assert after["saved_files"] == 3 - len(saved)
            assert after["recovery_counts"].get("already_saved", 0) == len(saved) - 1
            assert run(db)["status"] == "no_deferred_names"
        assert hits.count("/post") == 2 and ui.read_image_name.call_count == 4
        for p, state in saved.items():
            assert (p.read_bytes(), p.stat().st_mtime_ns) == state
        for p, leaf in zip(
            files, ("/render-first.png", "/render-photo.jpg", "/render-animation.gif"), strict=True
        ):
            assert p.read_bytes() == assets[leaf][1]
        print(
            json.dumps(
                {
                    "fault": fault,
                    "saved_before_restart": len(saved),
                    "unattempted_after_error": first["storage_unattempted_images"],
                    "added_after_restart": after["saved_files"],
                    "final_files": len(files),
                }
            )
        )


@pytest.mark.parametrize("case", ["initial", "late", "late_bare503", "excluded_only"])
def test_name_recovery_image_server_wait(browser, tmp_path, monkeypatch, case):
    from datetime import datetime, timedelta

    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Recovery cooldown")
    mime, body = assets["/post"]
    # Put excluded pictures at the end to preserve the recorded orders of the regular images.
    marker = (
        b'<div data-ad><img src="/ad"></div>'
        b'<a class="og-wrap" href="/other"><div class="og-img"><img src="/card"></div></a>'
    )
    assets["/post"] = (
        mime,
        body.replace(b'<span class="written_dccon">', marker + b'<span class="written_dccon">'),
    )
    ui = MagicMock(spec=WindowsUI)
    ui.read_image_name.side_effect = ["산.PNG", "움직임.GIF"]
    bind = MagicMock(return_value=ui)
    late = case in {"late", "late_bare503"}
    cooldown = 60 if case == "late_bare503" else 900
    recovered = False
    requests = []
    path = tmp_path / "db"
    with serve_fixtures(assets) as (origin, _):

        def route_image(route):
            leaf = route.request.url.removeprefix(origin)
            requests.append((leaf, clock.now()))
            if leaf in ("/ad", "/card"):
                status, seconds = 429, 3600
            elif not recovered and case == "initial" and leaf == "/render-first.png":
                status, seconds = 429, 600
            elif not recovered and (
                (case == "initial" and leaf == "/render-animation.gif") or leaf.endswith("?late")
            ):
                status, seconds = 503, 900
            else:
                route.continue_()
                return
            headers = (
                {}
                if case == "late_bare503" and leaf.endswith("?late")
                else {"Retry-After": str(seconds)}
            )
            route.fulfill(status=status, headers=headers, body="wait")

        @contextmanager
        def session(*args):
            with browser.new_context() as ctx:
                ctx.route("**/*", route_image)
                page = ctx.new_page()
                page.add_init_script(
                    "document.addEventListener('contextmenu', e=>e.preventDefault())"
                )

                class LoadedPage(LocalPage):
                    def goto(self, url, **kwargs):
                        response = super().goto(url, **kwargs)
                        page.wait_for_load_state("load")
                        return response

                if not recovered and late:
                    # The second regular image changes source after the first name is read.
                    def first_name_then_load(*args, **kwargs):
                        page.locator('img[alt="Owned GIF"]').evaluate(
                            """img => new Promise(resolve => {
                                img.onerror = resolve; img.src += '?late';
                            }).then(() => true)"""
                        )
                        return "산.PNG"

                    ui.read_image_name.side_effect = first_name_then_load
                yield LoadedPage(page, url, origin), bind

        monkeypatch.setattr(name_recovery, "reference_browser", session)

        def run():
            with closing(open_profiles(path)) as db:
                return name_recovery.recover_names(
                    db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
                )

        with closing(open_profiles(path)) as db, db:
            seed_name_holds(db, origin, profile.identity(), url, clock, "body_saved")
        first = run()
        if case == "excluded_only":
            assert first["status"] == "recovery_checked", first
            assert first["remaining_name_holds"] == 0 and first["saved_files"] == 2
            assert {"/ad", "/card"} <= {leaf for leaf, _ in requests}
            return
        assert first["status"] == "server_wait" and first["image_http_status"] == 503, first
        saved = int(late)
        assert ui.read_image_name.call_count == saved and first["saved_files"] == saved
        if not saved:
            bind.assert_not_called()
        assert first["remaining_name_holds"] == 2 - saved
        due = clock.now() + timedelta(seconds=cooldown)
        assert datetime.fromisoformat(first["next_request_kst"]) == due
        assert first["next_request_kst"] in summary_ko(first) and "503" in summary_ko(first)
        request_count = len(requests)
        if cooldown > 60:
            assert run()["status"] == "waiting" and len(requests) == request_count
        clock.sleep(cooldown - 1)
        recovered = True
        ui.read_image_name.side_effect = ["산.PNG", "움직임.GIF"][saved:]
        final = run()
        assert requests[request_count][1] == due
        assert final["status"] == "recovery_checked" and final["remaining_name_holds"] == 0, final
        assert final["saved_files"] == 2 - saved and ui.read_image_name.call_count == 2
        assert run()["status"] == "no_deferred_names"
        print(
            json.dumps(
                {
                    "image_wait_case": case,
                    "cooldown_seconds": cooldown,
                    "saved_before_wait": saved,
                    "added_on_resume": final["saved_files"],
                }
            )
        )


@pytest.mark.parametrize(
    "case", ["ads_icons_links", "videos_comments_cards", "regular_copy", "changed_post"]
)
def test_legacy_held_image_exclusions(browser, tmp_path, monkeypatch, case):
    from image_monitor.name_trial import run_name_trial
    from image_monitor.recorded_save import run_recorded_save

    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Excluded held images")
    mime, html = assets["/post"]
    leaves = ["render-first.png", "render-photo.jpg", "render-animation.gif"]
    if case == "videos_comments_cards":
        wrappers = ['div class="video_wrap"', 'div class="comment_wrap"', 'a class="og-wrap"']
        reasons = ["excluded_video_content", "excluded_comment_content", "excluded_link_preview"]
        labels = ["동영상 영역", "댓글 영역", "게시글 링크 미리보기"]
    else:
        wrappers = ["div data-ad", 'span class="written_dccon"', 'a href="https://youtu.be/video"']
        reasons = [
            "excluded_irrelevant_body_content",
            "excluded_body_dccon",
            "excluded_external_link_preview",
        ]
        labels = ["광고·프로필 등", "디시콘", "외부 링크 미리보기"]
    pictures = "".join(
        f'<{wrapper}><img src="/{leaf}"></{wrapper.split()[0]}>'
        for wrapper, leaf in zip(wrappers, leaves, strict=True)
    )
    if case == "regular_copy":
        pictures += '<img src="/render-first.png">'
    assets["/post"] = (
        mime,
        html.partition(b'<div class="write_div">')[0]
        + ('<div class="write_div">' + pictures + "</div></html>").encode(),
    )
    ui = MagicMock(spec=WindowsUI)
    ui.read_image_name.return_value = "같은 본문 사진.PNG"
    bind = MagicMock(return_value=ui)
    path = tmp_path / "db"
    with serve_fixtures(assets) as (origin, hits), browser.new_context() as ctx:
        page = ctx.new_page()
        page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
        monkeypatch.setattr(
            name_recovery,
            "reference_browser",
            lambda *_: nullcontext((LocalPage(page, url, origin), bind)),
        )

        def run(db):
            return name_recovery.recover_names(
                db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
            )

        with closing(open_profiles(path)) as db:
            with db:
                seed_name_holds(db, origin, profile.identity(), url, clock, "name_unresolved")
                if case == "changed_post":
                    db.execute("UPDATE inspected_posts SET published='2026-11-13T10:20:30+09:00'")
            result = run(db)
            assert result["status"] == "recovery_checked", result
            if case == "changed_post":
                assert result["recovery_counts"] == {"reference_changed": 3}
                assert result["remaining_name_holds"] == 3 and result["saved_files"] == 0
                ui.read_image_name.assert_not_called()
                return
            if case == "regular_copy":
                ui.read_image_name.assert_called_once()
                reasons[0] = "body_saved"
                labels = labels[1:]
                photo = (
                    tmp_path
                    / "saved-images"
                    / "normal-comic_new6"
                    / "post-17"
                    / "image-4"
                    / "같은 본문 사진.PNG"
                )
                assert photo.read_bytes() == assets["/render-first.png"][1]
            else:
                bind.assert_not_called()
                assert not (tmp_path / "saved-images").exists()
            assert all(label in summary_ko(result) for label in labels)
            assert result["remaining_name_holds"] == 0
            assert result["recovery_counts"] == dict.fromkeys(reasons, 1)
        with closing(open_profiles(path)) as db:
            assert run(db)["status"] == "no_deferred_names"
            if case != "regular_copy":
                assert run_name_trial(db, profile, None, tmp_path)["status"] == "no_recorded_image"
                with db:
                    db.execute("""INSERT INTO image_name_checks
                        SELECT scope,post,stable_key,browser,observed,
                               '옛 이름.png',NULL,'{}','match'
                        FROM search_body_images""")
                assert (
                    run_recorded_save(db, profile, None, tmp_path)["status"] == "no_name_reference"
                )
            assert hits.count("/post") == 1
        print(
            json.dumps(
                {
                    "case": case,
                    "saved": result["saved_files"],
                    "outcomes": result["recovery_counts"],
                }
            )
        )


@pytest.mark.parametrize(
    "case",
    ["resume", "resume_timeout", "lost_again", "native_input_started", "desktop_unavailable"],
)
def test_recovery_focus_between_images(browser, tmp_path, monkeypatch, case):
    from types import SimpleNamespace

    from image_monitor import name_trial
    from image_monitor.native_ui import NativeFocusError

    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Focus during recovery")
    path = tmp_path / "db"
    names = ["첫째.PNG", "둘째.jpg", "셋째.GIF"]
    reads = []
    clicks = []
    prompts = []
    restarting = False
    with serve_fixtures(assets) as (origin, hits):

        @contextmanager
        def session(*args):
            with browser.new_context() as context:
                page = context.new_page()
                page.add_init_script("""document.addEventListener('contextmenu', e => {
                    e.preventDefault(); window.lastPhoto = e.target.getAttribute('src');
                })""")
                ui = MagicMock(spec=WindowsUI)
                ui.stage = "desktop_guard"
                prepare_checks = 0

                def ready():
                    nonlocal prepare_checks
                    if restarting or reads != [names[0]] or ui.stage != "image_load":
                        return
                    prepare_checks += 1
                    # Last guard before the second photo's right click. At this point
                    # resuming can repeat inspection without repeating any menu input.
                    if prepare_checks == 2:
                        if case == "desktop_unavailable":
                            ui.input_desktop_state.return_value = ("unavailable", "unlocked")
                            WindowsUI.assert_input_desktop(ui)
                        elif case != "native_input_started":
                            raise NativeFocusError("focus left before right click")
                    if case == "lost_again" and prepare_checks == 5:
                        raise NativeFocusError("focus left after resume")

                def menu():
                    ui.stage = "context_menu"
                    leaf = page.evaluate("window.lastPhoto")
                    clicks.append(leaf)
                    if (
                        case == "native_input_started"
                        and not restarting
                        and leaf == "/render-photo.jpg"
                    ):
                        raise NativeFocusError("focus left after right click")

                def read():
                    ui.stage = "save_dialog"
                    name = names[len(reads)]
                    reads.append(name)
                    return name

                def approve(_):
                    prompts.append(True)
                    page.get_by_role("button", name="저장명 복구 계속").click()

                ui.assert_target_ready.side_effect = ready
                ui.click_save_image_menu.side_effect = menu
                ui.read_image_name.side_effect = read
                monkeypatch.setattr(page, "wait_for_timeout", approve)
                yield LocalPage(page, url, origin), lambda: ui
                ui.save_dialog.assert_not_called()

        monkeypatch.setattr(name_recovery, "reference_browser", session)
        if case == "resume_timeout":
            monotonic = iter([0, 121])
            monkeypatch.setattr(
                name_trial, "time", SimpleNamespace(monotonic=lambda: next(monotonic))
            )

        def run():
            with closing(open_profiles(path)) as db:
                return name_recovery.recover_names(
                    db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
                )

        with closing(open_profiles(path)) as db, db:
            seed_name_holds(db, origin, profile.identity(), url, clock, "name_unresolved")
        first = run()
        assert len(prompts) == int(case in {"resume", "lost_again"}), first
        if case == "resume":
            assert first["status"] == "recovery_checked" and first["saved_files"] == 3, first
            assert first["focus_resumptions"] == 1 and first["remaining_name_holds"] == 0
            assert "1회 재개" in summary_ko(first)
        else:
            assert first["status"] == "recovery_focus_interrupted", first
            assert first["focus_stop_reason"] == case and first["focus_stop_image_order"] == 2
            assert first["focus_unattempted_images"] == 1 and first["remaining_name_holds"] == 2
            assert first["saved_files"] == 1 and reads == names[:1]
            assert len(clicks) == 1 + int(case == "native_input_started")
            assert "글 17의 본문 2번째" in summary_ko(first)
            photo = (
                tmp_path / "saved-images" / "normal-comic_new6" / "post-17" / "image-1" / names[0]
            )
            stamp = photo.stat().st_mtime_ns
            restarting = True
            after = run()
            assert after["status"] == "recovery_checked" and after["saved_files"] == 2, after
            assert after["remaining_name_holds"] == 0 and photo.stat().st_mtime_ns == stamp
            assert photo.read_bytes() == assets["/render-first.png"][1]
        assert reads == names and clicks.count("/render-first.png") == 1
        assert hits.count("/post") == 1 + int(restarting)
        assert run()["status"] == "no_deferred_names"
        print(
            json.dumps(
                {
                    "focus_case": case,
                    "saved_before_restart": first["saved_files"],
                    "resume_button_clicks": len(prompts),
                    "final_images": len(reads),
                }
            )
        )
