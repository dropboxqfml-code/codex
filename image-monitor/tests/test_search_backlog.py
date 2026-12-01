import json
from contextlib import closing
from datetime import datetime, timedelta
from itertools import pairwise

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import (
    DEFAULTS,
    SearchProfile,
    _queued_candidates,
    collect_backlog,
    open_profiles,
    summary_ko,
)
from image_monitor.search_monitor import monitor


def seed(db, profile, started, ids):
    scope = profile.identity()
    with db:
        db.execute("INSERT INTO search_profiles VALUES (?,?)", (scope, started.isoformat()))
        db.executemany(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,0)",
            [(scope, str(n), started.isoformat()) for n in ids],
        )


class Panel:
    def __init__(self, clock):
        self.clock = clock
        self.stop = False
        self.updates = []

    def wait(self, seconds):
        self.clock.sleep(seconds)

    def stopped(self):
        return self.stop

    def update(self, message):
        self.updates.append(message)


@pytest.mark.parametrize("interrupt", ["none", "stop", "server_wait"])
def test_backlog_uses_saved_scope_and_resumes(browser, tmp_path, interrupt):
    clock = Clock()
    panel = Panel(clock)
    profile = SearchProfile.parse(DEFAULTS)
    other = SearchProfile.parse(DEFAULTS | {"keyword": "other"})
    initial = clock.now()
    path = tmp_path / "db"
    with closing(open_profiles(path)) as db:
        seed(db, profile, initial, range(1, 13))
        seed(db, other, initial, [99])
    clock.sleep(86400)
    image = fixture_assets("queue")["/render-first.png"][1]
    hits = []
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/photo"
    limited = False

    def serve(route):
        nonlocal limited
        if route.request.url == picture:
            route.fulfill(
                content_type="image/png",
                body=image,
                headers={"Content-Disposition": 'inline; filename="original.PNG"'},
            )
            return
        assert route.request.url.startswith(prefix)
        n = int(route.request.url.removeprefix(prefix))
        hits.append((n, clock.now()))
        if n == 2 and interrupt == "server_wait" and not limited:
            limited = True
            route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            return
        if n == 3:
            route.fulfill(status=404, body="deleted")
            return
        if n == 2 and interrupt == "stop":
            panel.stop = True
        stamp = "2026.11.28 09:00:00" if n == 4 else "2026.11.29 09:01:00"
        photo = f'<img src="{picture}">'
        if n == 2:
            photo = f'<a class="og-wrap" href="{prefix}23">{photo}</a>'
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
            f'<span class="gall_date" title="{stamp}">09:00</span>'
            '<span class="title_subject">본문</span></div>'
            f'<div class="write_div">{photo}</div>',
        )

    with browser.new_context() as ctx:
        page = ctx.new_page()
        ctx.route("**/*", serve)

        def run():
            with closing(open_profiles(path)) as db:
                result = collect_backlog(db, profile, page, tmp_path, panel, now=clock.now)
                assert result["list_pages"] == result["new_candidates"] == 0
                assert summary_ko(result)
                assert db.execute("SELECT count(*) FROM search_list_heads").fetchone()[0] == 0
                return result

        first = run()
        assert first["initial_pending"] == 12
        if interrupt == "none":
            assert first["pending_candidates"] == 2 and len(first["post_results"]) == 10
        elif interrupt == "stop":
            assert first["status"] == "cancelled" and first["pending_candidates"] == 10
            panel.stop = False
        else:
            assert first["status"] == "server_wait" and first["pending_candidates"] == 11
            assert run()["status"] == "waiting" and len(hits) == 2
            clock.sleep(600)
        remaining = run()
        if remaining["pending_candidates"]:
            remaining = run()
        assert remaining["pending_candidates"] == 0 and run()["status"] == "queue_empty"
        assert set(n for n, _ in hits) == set(range(1, 13))
        assert len(hits) == 12 + (interrupt == "server_wait")
        assert all(b[1] - a[1] >= timedelta(seconds=60) for a, b in pairwise(hits))
        files = list((tmp_path / "saved-images").rglob("original.PNG"))
        assert len(files) == 9 and all(p.read_bytes() == image for p in files)
        with closing(open_profiles(path)) as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM search_candidates WHERE scope=?", (other.identity(),)
                ).fetchone()[0]
                == 1
            )


def test_deferred_or_new_scope_needs_no_visit(tmp_path):
    clock = Clock()
    panel = Panel(clock)
    profile = SearchProfile.parse(DEFAULTS)
    with closing(open_profiles(tmp_path / "db")) as db:
        assert collect_backlog(db, profile, None, tmp_path, panel)["status"] == "queue_empty"
        assert db.execute("SELECT count(*) FROM search_profiles").fetchone()[0] == 0
        seed(db, profile, clock.now(), [1])
        with db:
            db.execute(
                "UPDATE search_candidates SET retry_after_utc=?",
                ((clock.now() + timedelta(hours=1)).isoformat(),),
            )
        out = collect_backlog(db, profile, None, tmp_path, panel, now=clock.now)
        assert out["status"] == "queue_deferred" and out["pending_candidates"] == 1
        assert "재시도 시각" in summary_ko(out)


def test_latest_connected_range_limits_order_and_retries(tmp_path):
    clock = Clock()
    panel = Panel(clock)
    profile = SearchProfile.parse(DEFAULTS)
    other = SearchProfile.parse(DEFAULTS | {"keyword": "other"})
    low = 10**19 - 3
    high = low + 11
    with closing(open_profiles(tmp_path / "db")) as db:
        seed(db, profile, clock.now(), [7, 9, low - 1, *range(low, high + 2)])

        def gap(owner, first, last, connected):
            clock.sleep(1)
            stamp = clock.now().isoformat()
            with db:
                db.execute(
                    """INSERT INTO search_gap_progress
                    (scope,observed,previous_head,current_head,attempted,page_ids,started,connected)
                    VALUES (?,?,?,?,?,'[]',1,?)""",
                    (
                        owner.identity(),
                        stamp,
                        json.dumps([str(first)]),
                        json.dumps([str(last)]),
                        stamp,
                        connected,
                    ),
                )

        def run():
            return collect_backlog(
                db, profile, None, tmp_path, panel, connected_only=True, now=clock.now
            )

        gap(other, 1, 99, True)
        gap(profile, 5, 9, False)
        assert run()["status"] == "no_connected_gap"
        gap(profile, 7, 9, True)
        gap(profile, low, high, True)
        gap(profile, 1, high + 1, False)
        gap(other, 7, 9, True)

        for n in range(low, high + 1):
            clock.sleep(1)
            with db:
                db.execute(
                    "UPDATE search_candidates SET first_seen=?, attempts=? WHERE post=?",
                    (clock.now().isoformat(), int(n == high), str(n)),
                )
        picked = _queued_candidates(
            db, profile.identity(), clock.now().isoformat(), 10, post_range=(str(low), str(high))
        )
        assert list(picked) == [str(n) for n in range(high - 1, high - 11, -1)]
        retry = clock.now() + timedelta(hours=1)
        with db:
            db.executemany(
                "UPDATE search_candidates SET retry_after_utc=? WHERE post=?",
                [(retry.isoformat(), str(n)) for n in range(low, high + 1)],
            )
        out = run()
        assert out["status"] == "queue_deferred" and out["initial_pending"] == 12
        assert out["backlog_scope"] == "latest_connected_gap"
        assert out["list_pages"] == out["detail_pages"] == 0
        assert datetime.fromisoformat(out["next_candidate_kst"]) == retry


@pytest.mark.parametrize("mode", ["recent_gap", "server_wait", "monitor"])
def test_pending_image_defers_one_post_and_resumes(browser, tmp_path, mode):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    panel = Panel(clock)
    path = tmp_path / "db"
    start = clock.now()
    with closing(open_profiles(path)) as db, db:
        seed(db, profile, start, [1, 2, 3])
        db.execute(
            """INSERT INTO search_gap_progress
            (scope,observed,previous_head,current_head,attempted,page_ids,started,connected)
            VALUES (?,?,'["1"]','["5"]',?,'[]',1,1)""",
            (profile.identity(), start.isoformat(), start.isoformat()),
        )
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/body.png"
    image = fixture_assets("defer")["/render-first.png"][1]
    stamp = "2026.11.29 09:00:01"
    hits = []
    recovered = False

    def serve(route):
        url = route.request.url
        if url == profile.url():
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{prefix}{n}">글</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for n in (3, 2, 1)
            )
            route.fulfill(content_type="text/html", body=f'<table class="gall_list">{rows}</table>')
            return
        if url == picture:
            route.fulfill(
                content_type="image/png",
                body=image,
                headers={"Content-Disposition": 'inline; filename="body.PNG"'},
            )
            return
        assert url.startswith(prefix)
        n = int(url.removeprefix(prefix))
        hits.append(n)
        if n == 2 and mode == "server_wait":
            route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            return
        # The complete image in the same post must wait for a complete snapshot.
        markup = f'<img src="{picture}">'
        markup += f'<a class="og-wrap" href="{prefix}7"><img src="{picture}"></a>'
        if n == 1 and not recovered:
            pixel = "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
            markup += f'<img width="4" height="4" src="data:image/gif;base64,{pixel}">'
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
            f'<span class="gall_date" title="{stamp}"></span><span class="title_subject">글</span>'
            f'</div><div class="write_div">{markup}</div>',
        )

    with browser.new_context() as ctx:
        ctx.route("**/*", serve)
        page = ctx.new_page()

        def backlog(db, retry_only=False):
            return collect_backlog(
                db,
                profile,
                page,
                tmp_path,
                panel,
                connected_only=True,
                retry_only=retry_only,
                now=clock.now,
            )

        with closing(open_profiles(path)) as db:
            empty = backlog(db, retry_only=True)
            assert empty["status"] == "queue_empty" and empty["initial_pending"] == 0
            if mode == "monitor":
                panel.stopped = lambda: len(hits) >= 3
                out = monitor(db, profile, page, tmp_path, start, panel, now=clock.now)
                batch = out["last_cycle"]
                assert out["status"] == "cancelled"
                assert out["last_image_deferral"]["pending_image_reasons"] == {
                    "display_url_unavailable_or_unsupported": 1
                }
            else:
                out = batch = backlog(db)
                assert batch["list_pages"] == 0
            assert out["excluded_image_reasons"] == {
                "post_link_preview": 1 if mode == "server_wait" else 3
            }
            assert "게시글 링크 미리보기" in summary_ko(out)
            assert out["image_deferred_posts"] == 1 and "1시간" in summary_ko(out)
            first = batch["post_results"][0]
            assert first["status"] == "images_pending" and first["saved_files"] == 0
            assert first["pending_image_reasons"] == {"display_url_unavailable_or_unsupported": 1}
            assert db.execute("SELECT count(*) FROM inspected_posts WHERE post='1'").fetchone() == (
                0,
            )
            (retry,) = db.execute(
                "SELECT retry_after_utc FROM search_candidates WHERE post='1'"
            ).fetchone()
            deadline = datetime.fromisoformat(retry)
            assert deadline == datetime.fromisoformat(first["post_retry_after_kst"])
            assert deadline == start + timedelta(hours=1, minutes=int(mode == "monitor"))
            if mode == "server_wait":
                assert hits == [1, 2] and out["status"] == "server_wait"
                assert out["pending_candidates"] == 3 and backlog(db)["status"] == "waiting"
                return
            assert batch["status"] == "page_checked" and hits == [1, 2, 3]
            assert out["pending_candidates"] == 1 and out["saved_files"] == 2
        panel = Panel(clock)
        with closing(open_profiles(path)) as db:
            with db:
                db.executemany(
                    """INSERT INTO search_candidates(scope,post,first_seen,uncertain,attempts)
                       VALUES(?,?,?,0,?)""",
                    [
                        (profile.identity(), str(n), start.isoformat(), tries)
                        for n, tries in [(4, 0), (6, 1)]
                    ],
                )
            early = backlog(db, retry_only=True)
            assert early["backlog_scope"] == "latest_connected_gap_retries"
            assert early["initial_pending"] == 1
            assert early["status"] == "queue_deferred" and early["detail_pages"] == 0
            assert early["next_candidate_kst"] == first["post_retry_after_kst"]
            clock.sleep((deadline - clock.now()).total_seconds())
            recovered = True
            final = backlog(db, retry_only=True)
            assert final["status"] == "page_checked" and final["pending_candidates"] == 0
            assert final["saved_files"] == 1 and hits == [1, 2, 3, 1]
            # alpha.61 saved an attempt count without a per-post retry timestamp.
            with db:
                db.execute(
                    """INSERT INTO search_candidates(scope,post,first_seen,uncertain,attempts)
                       VALUES(?,'5',?,0,1)""",
                    (profile.identity(), start.isoformat()),
                )
            legacy = backlog(db, retry_only=True)
            assert legacy["initial_pending"] == legacy["saved_files"] == 1
            assert hits == [1, 2, 3, 1, 5]
            empty = backlog(db, retry_only=True)
            assert empty["status"] == "queue_empty" and empty["list_pages"] == 0
            assert "재시도할 대기 글이 없습니다" in summary_ko(empty)
            assert set(db.execute("SELECT post FROM search_candidates")) == {("4",), ("6",)}
            files = list(tmp_path.rglob("body.PNG"))
            assert len(files) == 4 and all(f.read_bytes() == image for f in files)


@pytest.mark.parametrize(
    "fault",
    [
        "body_count",
        "body_missing",
        "images_changed",
        "stabilizes",
        "other_identity",
        "browser_failure",
    ],
)
def test_snapshot_failure_only_defers_confirmed_post_structure(
    browser, tmp_path, monkeypatch, fault
):
    from image_monitor import configured_search
    from image_monitor.dcinside import DCSnapshotError

    clock = Clock()
    start = clock.now()
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    path = tmp_path / "db"
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/photo.png"
    image = fixture_assets("snapshot")["/render-first.png"][1]
    seen = []
    recovered = False
    stamp = "2026.11.29 09:00:01"

    def serve(route):
        url = route.request.url
        if url == picture:
            route.fulfill(
                content_type="image/png",
                body=image,
                headers={"Content-Disposition": 'inline; filename="body.PNG"'},
            )
            return
        if url == profile.url():
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{post}</td><td class="gall_tit">'
                f'<a href="{prefix}{post}">글</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for post in (3, 2, 1)
            )
            html = f'<table class="gall_list">{rows}</table>'
        else:
            post = int(url.removeprefix(prefix))
            seen.append(post)
            html = (
                f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamp}"></span>'
                f'<span class="title_subject">글</span></div>'
                f'<div class="write_div"><img src="{picture}"></div>'
            )
            if post == 2 and fault == "body_missing" and not recovered:
                html = html.replace('class="write_div"', 'class="other"')
            if post == 2 and fault == "body_count" and not recovered:
                html += '<div class="write_div">다른 본문</div>'
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    original = configured_search.inspect_post
    snapshot_reads = 0

    def inspect(page, **options):
        nonlocal snapshot_reads
        if page.url == prefix + "2" and not recovered:
            snapshot_reads += 1
            if fault == "stabilizes" and snapshot_reads == 1:

                def insert_preview():
                    page.evaluate("""document.querySelector('.write_div').insertAdjacentHTML(
                        'beforeend', '<a class="og-wrap" href="?id=comic_new6&no=7"><img></a>')""")

                return original(page, before_interaction=insert_preview, **options)
            if fault == "body_missing":
                return original(page, timeout_ms=100, **options)
            if fault == "browser_failure":
                raise DCSnapshotError("Post body inspection failed") from RuntimeError()
            if fault == "other_identity":
                page.evaluate("history.replaceState(null, '', '?id=comic_new6&no=99')")
            if fault in {"images_changed", "other_identity"}:
                raise DCSnapshotError(
                    "Body image collection changed during inspection",
                    structure_issue="images_changed",
                )
        return original(page, **options)

    monkeypatch.setattr(configured_search, "inspect_post", inspect)
    with browser.new_context() as ctx:
        ctx.route("**/*", serve)
        page = ctx.new_page()
        with closing(open_profiles(path)) as db:
            seed(db, profile, start, [1, 2, 3])
            report = monitor(
                db, profile, page, tmp_path, start, Panel(clock), cycle_limit=1, now=clock.now
            )
            failure = report["last_cycle"]["post_results"][1]
            assert snapshot_reads == (2 if fault in {"stabilizes", "images_changed"} else 1)
            if fault == "stabilizes":
                assert report["status"] == "monitor_completed" and seen == [1, 2, 3]
                assert report["image_list_rechecks"] == report["image_list_confirmations"] == 1
                assert failure["queue_completed"] == failure["saved_files"] == 1
                assert failure["excluded_image_reasons"] == {"post_link_preview": 1}
                assert (
                    report["pending_candidates"] == 0 and "structure_deferred_posts" not in report
                )
                assert len(list(tmp_path.rglob("body.PNG"))) == report["saved_files"] == 3
                return
            if fault == "images_changed":
                assert (
                    report["image_list_rechecks"] == 1 and report["image_list_confirmations"] == 0
                )
            assert failure["error_type"] == "DCSnapshotError" and failure["http_status"] == 200
            assert failure["snapshot_target_confirmed"] == (fault != "other_identity")
            retry, available = db.execute(
                "SELECT retry_after_utc,unavailable FROM search_candidates "
                "WHERE scope=? AND post='2'",
                (scope,),
            ).fetchone()
            assert available == 0
            assert not db.execute("SELECT 1 FROM inspected_posts WHERE post='2'").fetchone()
            assert not list(tmp_path.rglob("post-2"))
            if fault in {"other_identity", "browser_failure"}:
                assert report["status"] == "inspection_failed" and seen == [1, 2]
                assert not retry and "structure_deferred_posts" not in report
                if fault == "browser_failure":
                    assert failure["snapshot_cause_type"] == "RuntimeError"
                return
            assert report["status"] == "monitor_completed" and seen == [1, 2, 3]
            assert report["saved_files"] == report["queue_change"]["completed"] == 2
            assert report["last_structure_deferral"]["structure_issue"] == fault
            assert (
                report["structure_deferred_posts"] == report["queue_change"]["retry_waiting"] == 1
            )
            assert "본문 구조" in summary_ko(report)
            deadline = datetime.fromisoformat(retry)
            assert deadline == datetime.fromisoformat(failure["post_retry_after_kst"])

        with closing(open_profiles(path)) as db:
            recovered = True
            clock.sleep((deadline - clock.now()).total_seconds() - 1)
            early = collect_backlog(db, profile, page, tmp_path, Panel(clock), now=clock.now)
            assert early["status"] == "queue_deferred" and seen == [1, 2, 3]
            clock.sleep(1)
            if fault == "images_changed":
                with db:
                    db.executemany(
                        "INSERT INTO search_candidates(scope,post,first_seen,uncertain) "
                        "VALUES(?,?,?,0)",
                        [(scope, str(n), start.isoformat()) for n in (4, 5, 6, 7)],
                    )
                    db.execute(
                        "UPDATE search_candidates SET retry_after_utc=? WHERE post='4'",
                        ((clock.now() + timedelta(days=1)).isoformat(),),
                    )
                final = monitor(
                    db,
                    profile,
                    page,
                    tmp_path,
                    clock.now(),
                    Panel(clock),
                    cycle_limit=1,
                    now=clock.now,
                )
                assert final["due_retry_attempts"] == final["due_retry_completed"] == 1
                assert final["last_cycle"]["post_results"][0]["selection_reason"] == "due_retry"
                assert seen[3] == 2 and 4 not in seen
                assert final["pending_candidates"] == 2
                return
            final = collect_backlog(db, profile, page, tmp_path, Panel(clock), now=clock.now)
            assert seen == [1, 2, 3, 2] and final["pending_candidates"] == 0
            assert final["saved_files"] == 1
            assert len(list(tmp_path.rglob("body.PNG"))) == 3
