import sqlite3
from contextlib import closing
from datetime import timedelta
from itertools import pairwise
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.search_monitor import StatusPanel, monitor


def test_panel_accepts_stop_during_wait_and_on_close(browser):
    with browser.new_context() as ctx:
        page = ctx.new_page()
        panel = StatusPanel(page)
        panel.update("목록 확인 중")
        assert page.get_by_role("status").inner_text() == "목록 확인 중" and not panel.stopped()
        page.evaluate("setTimeout(() => document.querySelector('button').click(), 50)")
        panel.wait(3)
        assert panel.stopped()
        page.close()
        assert panel.stopped()


@pytest.mark.parametrize(
    "end", ["stop_before_post", "stop_before_list", "server_wait", "picture_priority", "bounded"]
)
def test_monitor_prioritizes_new_post_and_preserves_backlog(browser, tmp_path, end):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    stamp = "2026.11.29 09:00:10"
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    image = fixture_assets("trial")["/render-first.png"][1]
    picture_test = end == "picture_priority"
    marker = '<span class="icon_pic" style="display:inline-block;width:8px;height:8px"></span>'
    marked_ids = {"25", "21", "20"} if picture_test else set()
    if picture_test:
        # Simulate alpha.50 with two surviving queue entries, one of which reappears with a marker.
        with closing(sqlite3.connect(tmp_path / "db")) as legacy, legacy:
            legacy.execute("""CREATE TABLE search_candidates(
                scope TEXT NOT NULL, post TEXT NOT NULL, first_seen TEXT NOT NULL,
                uncertain INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                unavailable INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,post))""")
            legacy.executemany(
                "INSERT INTO search_candidates VALUES(?,?,?,0,0,0)",
                [(profile.identity(), n, "2026-11-29T00:00:00+00:00") for n in ("18", "21")],
            )
    lists = []
    posts = []

    def serve(route):
        url = route.request.url
        if url == profile.url():
            lists.append(clock.now())
            ids = ["25", "24", "23", "22", "21", "20"] if len(lists) == 1 else ["27", "26", "25"]
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{prefix}{n}">{marker if n in marked_ids else ""}'
                f'그림</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for n in ids
            )
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<table class="gall_list">{rows}</table>',
            )
        elif url.startswith(prefix):
            n = parse_qs(urlsplit(url).query)["no"][0]
            posts.append(n)
            if end == "server_wait" and n == "27":
                route.fulfill(
                    status=429,
                    body="wait",
                    content_type="text/html",
                    headers={"Retry-After": "600"},
                )
                return
            body_stamp = stamp
            if end == "bounded":
                body_stamp = {"21": "2026.11.28 23:59:59", "22": "2026.11.29 09:00:00"}.get(
                    n, stamp
                )
            picture = f'<img src="https://images.example/{n}">'
            if picture_test and n == "21":
                picture = f"<div data-ad>{picture}</div>"
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"""
                 <div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>
                 <span class="gall_date" title="{body_stamp}">09:00</span>
                 <span class="title_subject">그림</span></div>
                 <div class="write_div">{picture}</div>""",
            )
        elif url.startswith("https://images.example/"):
            route.fulfill(
                body=image,
                content_type="image/png",
                headers={"Content-Disposition": 'inline; filename="name.PNG"'},
            )
        else:
            route.abort()

    class Panel:
        stop = False

        def stopped(self):
            return self.stop

        def update(self, text):
            assert "회차" in text

        def wait(self, seconds):
            if end == "stop_before_post" and len(posts) == 4:
                self.stop = True
            elif (end == "stop_before_list" or picture_test) and len(posts) == 6:
                self.stop = True
            else:
                clock.sleep(seconds)

    with browser.new_context() as ctx, closing(open_profiles(tmp_path / "db")) as db:
        ctx.route("**/*", serve)
        if end == "bounded":
            with db:
                db.execute(
                    "INSERT INTO search_profiles VALUES (?,?)",
                    (profile.identity(), "2026-11-28T00:00:00+00:00"),
                )
            clock.sleep(0.5)
        report = monitor(
            db,
            profile,
            ctx.new_page(),
            tmp_path,
            clock.now(),
            Panel(),
            cycle_limit=2 if end in {"bounded", "server_wait", "stop_before_post"} else None,
            now=clock.now,
        )
        assert len(lists) == report["list_pages"] == 2
        assert report["first_list_requests"] == 2
        assert (
            report["max_first_list_interval_seconds"]
            == (lists[1] - lists[0]).total_seconds()
            == 240
        )
        if picture_test:
            assert posts == ["25", "21", "18", "27", "20", "24"]
            assert report["picture_marker_rows"] == 4
            assert report["picture_priority_attempts"] == 2
            assert (
                report["picture_priority_with_images"]
                == report["picture_priority_saved_files"]
                == 1
            )
            assert [t["selection_reason"] for t in report["last_cycle"]["post_results"]] == [
                "new",
                "picture",
                "oldest",
            ]
            assert report["last_cycle"]["post_results"][1]["candidate_on_current_page"] is False
        else:
            assert posts[:4] == ["25", "24", "23", "27"]
        assert report["head_checks"] == {"baseline": 1, "overlap": 1}
        assert report["followup_pages"] == report["followup_new_candidates"] == 0
        assert report["new_candidates"] == (7 if picture_test else 8)
        if end == "server_wait":
            assert len(posts) == 4 and report["status"] == "server_wait"
            assert "다음 요청 가능 시각" in summary_ko(report)
            visited = 3
        else:
            if end == "bounded":
                assert report["status"] == "monitor_completed"
                assert report["monitor_cycles"] == report["cycle_limit"] == 2
                assert report["session_post_saved_files"] == 4
                assert [
                    p["session_date_decision"] for p in report["last_cycle"]["post_results"]
                ] == ["in_range", "unknown", "outside"]
                assert "4장을 저장했습니다" in summary_ko(report)
            else:
                assert report["status"] == "cancelled"
            visited = 4 if end == "stop_before_post" else 6
            assert len(posts) == visited
            if end == "stop_before_list":
                assert posts[4:] == ["22", "21"]
                assert report["final_list_check"]["list_pages"] == 0
        assert report["detail_pages"] == visited
        remaining = (9 if picture_test else 8) - visited
        saved = visited - 1 if picture_test else visited
        assert report["saved_files"] == saved
        assert report["image_save_counts"] == {"body_saved": saved}
        change = report["queue_change"]
        assert change["initial"] == (2 if picture_test else 0)
        assert change["final"] == remaining
        assert change["delta"] == report["new_candidates"] - visited
        assert change["completed"] == visited and change["unavailable"] == 0
        assert change["retry_waiting"] == 0 and change["oldest_wait_seconds"] > 0
        assert "최장 대기 시간" in summary_ko(report)
        assert report["pending_candidates"] == remaining
        assert db.execute("SELECT COUNT(*) FROM search_candidates").fetchone()[0] == remaining
        assert len(list((tmp_path / "saved-images").rglob("name.PNG"))) == saved


def test_stopping_before_first_request_measures_whole_persisted_queue(tmp_path):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    key = profile.identity()
    now = clock.now()
    old = (now - timedelta(days=2)).isoformat()
    with closing(open_profiles(tmp_path / "db")) as db, db:
        db.executemany(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,0)",
            [(key, str(n), now.isoformat()) for n in range(1000)]
            + [(key, "1000", old), ("other", "1001", old), (key, "1002", old)],
        )
        db.execute("UPDATE search_candidates SET unavailable=1 WHERE post='1002'")
        db.execute(
            "UPDATE search_candidates SET retry_after_utc=? WHERE post='1000'",
            ((now + timedelta(hours=1)).isoformat(),),
        )
    with closing(open_profiles(tmp_path / "db")) as db:
        report = monitor(
            db,
            profile,
            None,
            tmp_path,
            now,
            SimpleNamespace(stopped=lambda: True),
            now=clock.now,
            session_only=True,
        )
    assert report["monitor_cycles"] == report["first_list_requests"] == 0
    assert report["max_first_list_interval_seconds"] is None
    assert report["queue_change"] == dict(
        initial=1001,
        final=1001,
        delta=0,
        completed=0,
        unavailable=0,
        retry_waiting=1,
        oldest_wait_seconds=172800,
    )


def test_session_only_filters_list_and_body_and_preserves_queue(browser, tmp_path):
    from test_search_backlog import Panel, seed

    clock = Clock()
    clock.sleep(0.5)
    profile = SearchProfile.parse(DEFAULTS)
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/new.png"
    image = fixture_assets("session")["/render-first.png"][1]
    old = "2026.11.28 20:00:00"
    boundary = "2026.11.29 09:00:00"
    new = "2026.11.29 09:00:10"
    future = "2026.12.01 09:00:00"
    lists = []
    hits = []
    rows = [
        [(11, old), (10, boundary)],
        [(19, new), (18, new), (17, new), (16, new), (15, new), (14, future), (11, old)],
        [(19, new), (11, old)],
    ]

    def serve(route):
        if route.request.url == profile.url():
            entries = rows[min(len(lists), len(rows) - 1)]
            lists.append(clock.now())
            content = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{url}{n}">글</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for n, stamp in entries
            )
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<table class="gall_list">{content}</table>',
            )
        elif route.request.url == picture:
            route.fulfill(
                content_type="image/png",
                body=image,
                headers={"Content-Disposition": 'inline; filename="body.PNG"'},
            )
        else:
            n = int(route.request.url.removeprefix(url))
            hits.append(n)
            stamp = {19: old, 18: boundary}.get(n, new)
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamp}"></span>'
                '<span class="title_subject">글</span>'
                f'</div><div class="write_div"><img src="{picture}"></div>',
            )

    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
        seed(db, profile, clock.now() - timedelta(days=2), [7, 16])
        with db:
            db.execute(
                "UPDATE search_candidates SET retry_after_utc=? WHERE post='16'",
                ((clock.now() + timedelta(days=1)).isoformat(),),
            )
        ctx.route("**/*", serve)
        page = ctx.new_page()

        def run(limit):
            return monitor(
                db,
                profile,
                page,
                tmp_path,
                clock.now(),
                Panel(clock),
                now=clock.now,
                session_only=True,
                cycle_limit=limit,
            )

        report = run(3)
        assert len(lists) == 3 and hits == [19, 18, 17, 15]
        assert report["session_filtered_rows"] == 5
        assert report["new_candidates"] == 4
        assert report["session_skipped_posts"] == 2
        assert report["session_pending_candidates"] == 1
        assert report["status"] == "monitor_completed"
        assert report["session_post_saved_files"] == report["saved_files"] == 2
        assert set(db.execute("SELECT post FROM search_candidates")) == {
            ("7",),
            ("16",),
            ("18",),
            ("19",),
        }
        assert {row[0] for row in db.execute("SELECT post FROM inspected_posts")} == {"15", "17"}
        files = list(tmp_path.rglob("body.PNG"))
        assert len(files) == 2 and all(path.read_bytes() == image for path in files)
        assert "이번 실행의 새 글 후보 1건" in summary_ko(report)
        # A second monitor run on the same connection gets its own start time.
        again = run(1)
        assert again["session_pending_candidates"] == again["detail_pages"] == 0


@pytest.mark.parametrize(
    "end",
    [
        "saved",
        "last_cycle",
        "limit",
        "server_wait",
        "cancelled",
        "fixed_ten",
        "fixed_last",
        "short_post",
    ],
)
def test_monitor_cycle_limit_with_a_real_new_file(browser, tmp_path, end):
    from test_search_backlog import Panel, seed

    clock = Clock()
    start = clock.now()
    panel = Panel(clock)
    profile = SearchProfile.parse(DEFAULTS)
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/new.png"
    image = fixture_assets("until-save")["/render-first.png"][1]
    lists = []
    opened = []
    stamped = "2026.11.29 09:00:05"
    save_cycle = 10 if end in {"last_cycle", "fixed_last"} else 4

    post_cycles = []
    fixed = end in {"fixed_ten", "fixed_last", "short_post"}

    def serve(route):
        url = route.request.url
        if url == profile.url():
            lists.append(clock.now())
            assert len(lists) <= 10
            rows = [(10, "2026.11.28 20:00:00")]
            if len(lists) >= 3:
                rows.insert(0, (11, stamped))
            if len(lists) >= save_cycle and end != "limit":
                rows = [(13, stamped), (12, stamped), *rows]
            content = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{prefix}{n}">글</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for n, stamp in rows
            )
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<table class="gall_list">{content}</table>',
            )
        elif url == picture:
            if fixed or end in {"saved", "server_wait", "cancelled"}:
                clock.sleep(59 if end == "short_post" else 150)
            route.fulfill(
                content_type="image/png",
                body=image,
                headers={"Content-Disposition": 'inline; filename="fresh.PNG"'},
            )
        else:
            n = int(url.removeprefix(prefix))
            opened.append(n)
            post_cycles.append(len(lists))
            if n == 12 and end == "server_wait":
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                return
            if n == 13 and end == "cancelled":
                panel.stop = True
            photo = f'<img src="{picture}">'
            if n == 11:
                photo = f'<div class="ad_wrap">{photo}</div>'
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamped}"></span>'
                f'<span class="title_subject">글</span></div><div class="write_div">{photo}</div>',
            )

    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
        seed(db, profile, start - timedelta(days=1), [7])
        ctx.route("**/*", serve)
        report = monitor(
            db,
            profile,
            ctx.new_page(),
            tmp_path,
            start,
            panel,
            until_session_save=not fixed,
            session_only=fixed,
            cycle_limit=10 if fixed else None,
            post_timer=lambda: clock.now().timestamp(),
            now=clock.now,
        )
        assert bool(report.get("until_session_save")) == (not fixed)
        assert report["session_only"]
        assert report["cycle_limit"] == 10
        assert (
            report["monitor_cycles"]
            == len(lists)
            == (10 if fixed or end == "limit" else save_cycle)
        )
        assert report["first_list_requests"] == len(lists)
        longest = max((b - a).total_seconds() for a, b in pairwise(lists))
        assert report["max_first_list_interval_seconds"] == longest
        assert report["excluded_image_reasons"] == {"irrelevant_body_content": 1}
        if end in {"server_wait", "cancelled"}:
            assert report["status"] == end and "monitor_end_reason" not in report
        elif fixed:
            assert report["status"] == "monitor_completed" and "monitor_end_reason" not in report
            assert report["slow_post_yields"] == int(end == "fixed_ten")
            assert report["max_post_work_seconds"] == (59 if end == "short_post" else 150)
            assert post_cycles == [3, save_cycle, save_cycle + int(end == "fixed_ten")]
            if end != "fixed_last":
                assert longest == (270 if end == "fixed_ten" else 298)
            assert "10회차" in summary_ko(report)
        else:
            assert report["status"] == "monitor_completed"
            assert report["monitor_end_reason"] == (
                "cycle_limit" if end == "limit" else "first_session_save"
            )
            assert f"{len(lists)}회차" in summary_ko(report)
        expected = {"limit": [11], "cancelled": [11, 13]}.get(end, [11, 13, 12])
        assert opened == expected
        saved = 0 if end == "limit" else (1 if end in {"server_wait", "cancelled"} else 2)
        assert report["saved_files"] == report["session_post_saved_files"] == saved
        files = list(tmp_path.rglob("fresh.PNG"))
        assert len(files) == saved and all(path.read_bytes() == image for path in files)


def test_monitor_processes_fresh_and_old_posts_with_over_1000_pending(browser, tmp_path):
    from test_search_backlog import Panel, seed

    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    started = clock.now() - timedelta(days=2)
    stamp = "2026.11.29 09:00:00"
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    opened = []

    def serve(route):
        url = route.request.url
        if url == profile.url():
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{prefix}{n}">글</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for n in range(1010, 1004, -1)
            )
            body = f'<table class="gall_list">{rows}</table>'
        elif url.startswith(prefix):
            opened.append(int(url.removeprefix(prefix)))
            body = (
                f'<div class="gallview_head"><span class="gall_date" title="{stamp}">09:00</span>'
                '<span class="gall_writer" data-nick="닉"></span>'
                '<span class="title_subject">글</span></div><div class="write_div">본문</div>'
            )
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=body)

    with browser.new_context() as ctx, closing(open_profiles(tmp_path / "db")) as db:
        seed(db, profile, started, range(1, 1002))
        # Of two older, previously attempted candidates, only one is eligible now.
        older = started - timedelta(days=1)
        with db:
            db.execute(
                "UPDATE search_candidates SET first_seen=?, attempts=2 WHERE post IN ('5','6')",
                (older.isoformat(),),
            )
            db.execute(
                "UPDATE search_candidates SET retry_after_utc=? WHERE post='5'",
                ((clock.now() + timedelta(hours=1)).isoformat(),),
            )
        ctx.route("**/*", serve)
        report = monitor(
            db,
            profile,
            ctx.new_page(),
            tmp_path,
            clock.now(),
            Panel(clock),
            cycle_limit=1,
            now=clock.now,
        )
        assert report["status"] == "monitor_completed", report
        assert opened == [1010, 6, 1]
        assert report["oldest_priority_attempts"] == 1
        assert report["oldest_priority_max_wait_seconds"] == 3 * 86400 + 120
        assert "오래 기다린 순서로 1건" in summary_ko(report)
        assert report["new_candidates"] == 6
        assert report["queue_change"] == dict(
            initial=1001,
            final=1004,
            delta=3,
            completed=3,
            unavailable=0,
            retry_waiting=1,
            oldest_wait_seconds=int((clock.now() - older).total_seconds()),
        )
