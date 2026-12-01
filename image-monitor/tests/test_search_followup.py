import json
from contextlib import closing

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, preview


@pytest.mark.parametrize(
    "scenario", ["overlap", "missing", "unresolved", "interrupted", "rate_limit", "upgrade"]
)
def test_followup_from_saved_head(browser, tmp_path, scenario):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS | {"search": "search_subject", "keyword": "사진"})
    first = profile.url()
    second = first.replace("page=1", "page=2")
    head = ["13", "12"]
    later = ["24", "23"]
    requests = []
    retry = scenario == "rate_limit"
    stopped = False

    def serve(route):
        nonlocal stopped
        url = route.request.url
        requests.append(url)
        if url not in (first, second):
            route.abort()
            return
        if url == second and retry:
            route.fulfill(
                status=429, content_type="text/html", body="wait", headers={"Retry-After": "600"}
            )
            return
        ids = (
            head if url == first else ["23", "22", "21", "13" if scenario != "unresolved" else "20"]
        )
        link = second if scenario != "missing" else second.replace("search_subject", "search_name")
        marker = '<span class="icon_pic" style="display:inline-block;width:9px;height:9px"></span>'
        rows = "".join(
            f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
            f'<a href="/board/view/?id=comic_new6&no={n}">'
            f"{marker if n == '22' else ''}사진</a></td>"
            f'<td class="gall_writer">작성자</td><td class="gall_date" '
            f'title="2026.11.29 09:00:10">09:00</td></tr>'
            for n in ids
        )
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<table class="gall_list">{rows}</table>'
            f'<div class="bottom_paging_box"><a href="{link}">2</a></div>',
        )

    with browser.new_context() as ctx:
        ctx.route("**/*", serve)

        def run(stop_after, *, expect_head=None):
            nonlocal stopped
            stopped = False
            initial = len(requests)

            def wait(seconds):
                nonlocal stopped
                if len(requests) - initial >= stop_after:
                    stopped = True
                else:
                    clock.sleep(seconds)

            with closing(open_profiles(tmp_path / "db")) as db:
                if expect_head:
                    assert set(
                        json.loads(db.execute("SELECT posts FROM search_list_heads").fetchone()[0])
                    ) == set(expect_head)
                page = ctx.new_page()
                try:
                    return preview(
                        db,
                        profile,
                        page,
                        now=clock.now,
                        sleep=wait,
                        collect_root=tmp_path,
                        batch=True,
                        prefer_fresh=True,
                        stop_requested=lambda: stopped,
                    )
                finally:
                    page.close()

        if scenario == "upgrade":
            with closing(open_profiles(tmp_path / "db")) as db, db:
                db.execute(
                    "INSERT INTO inspected_posts VALUES (?,?,?,?,?)",
                    (profile.identity(), "11", "2026-11-29T09:00:01+09:00", "in_range", 1),
                )
            initial = run(2)
            assert initial["head_check"] == "baseline_with_second"
            assert initial["second_page"]["new_candidates"] == 3
            assert initial["unresolved_windows"] == 0
            assert run(1)["head_check"] == "overlap" and requests == [first, second, first]
            return
        baseline = run(1)
        assert baseline["head_check"] == "baseline" and baseline["pending_candidates"] == 2
        head = later
        if scenario in ("interrupted", "rate_limit"):
            failed = run(1 if scenario == "interrupted" else 2, expect_head=["13", "12"])
            assert failed["status"] == ("cancelled" if scenario == "interrupted" else "server_wait")
            assert failed["head_check"] == "followup_pending" and failed["pending_candidates"] == 4
            if retry:
                assert run(1)["status"] == "waiting"
                clock.sleep(600)
                retry = False
        before = len(requests)
        result = run(1 if scenario == "missing" else 2, expect_head=["13", "12"])
        assert result["list_pages"] == (1 if scenario == "missing" else 2)
        assert requests[before:] == ([first] if scenario == "missing" else [first, second])
        assert result["unresolved_windows"] == int(scenario in ("unresolved", "missing"))
        if scenario == "missing":
            assert result["head_check"] == "no_verified_link"
        else:
            expected = 3 if scenario == "unresolved" else 2
            assert result["second_page"]["new_candidates"] == expected
            assert result["second_page"]["picture_marker_rows"] == 1
            assert result["picture_marker_rows"] == 1
            assert result["pending_candidates"] == 4 + expected
            assert result["head_check"] == (
                "no_overlap_in_two_pages" if scenario == "unresolved" else "overlap_on_second"
            )
        again = run(1, expect_head=later)
        assert again["head_check"] == "overlap" and again["list_pages"] == 1
        assert (
            again["new_candidates"] == 0
            and again["unresolved_windows"] == result["unresolved_windows"]
        )

        with closing(open_profiles(tmp_path / "db")) as db:
            gaps = db.execute(
                "SELECT previous_head,current_head FROM search_unresolved_windows"
            ).fetchall()
            assert len(gaps) == again["unresolved_windows"]
            if gaps:
                assert set(json.loads(gaps[0][0])) == {"13", "12"}
                assert set(json.loads(gaps[0][1])) == set(later)


@pytest.mark.parametrize(
    "end", ["overlap", "gap", "wrong_scope", "retry", "stop", "collect", "session_collect"]
)
def test_monitor_reaches_third_page_only_through_verified_link(browser, tmp_path, end):
    from image_monitor.configured_search import summary_ko
    from image_monitor.search_monitor import monitor

    profile = SearchProfile.parse(DEFAULTS)
    clock = Clock()
    pages = [profile.url().replace("page=1", f"page={n}") for n in range(1, 5)]
    stamp = "2026.11.29 09:00:10"
    collecting = end in {"collect", "session_collect"}
    seen = []
    interrupted = end in {"stop", "retry"}

    post_base = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/third.png"
    visited = []
    marker = '<span class="icon_pic" style="display:inline-block;width:8px;height:8px"></span>'

    def serve(route):
        url = route.request.url
        if collecting and url == picture:
            from test_windows_post_pipeline import fixture_assets

            route.fulfill(
                content_type="image/png",
                body=fixture_assets("third page")["/render-first.png"][1],
                headers={"Content-Disposition": 'inline; filename="third.PNG"'},
            )
            return
        if collecting and url.startswith(post_base):
            post = url.removeprefix(post_base)
            visited.append(post)
            image = f'<img src="{picture}">' if post == "35" else ""
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamp}">09:00</span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div">{image}</div>',
            )
            return
        seen.append(url)
        assert url in pages[:3]
        n = pages.index(url)
        if n == 2 and end == "retry" and interrupted:
            route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            return
        # The middle page is unordered; both follow-ups contain a duplicate.
        ids = [["40", "39"], ["39", "37", "38"], ["37", "35", "19" if end != "gap" else "34"]][n]
        rows = "".join(
            f'<tr class="ub-content"><td class="gall_num">{post}</td><td class="gall_tit">'
            f'<a href="/board/view/?id=comic_new6&no={post}">'
            f"{marker if post == '35' else ''}사진</a></td>"
            f'<td class="gall_writer">닉</td><td class="gall_date" title="{stamp}">09:00</td></tr>'
            for post in ids
        )
        next_url = pages[n + 1]
        if n == 1 and end == "wrong_scope":
            next_url = next_url.replace("id=comic_new6", "id=other")
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<table class="gall_list">{rows}</table><div class="bottom_paging_box">'
            f'<a href="{next_url}">{n + 2}</a></div>',
        )

    class Panel:
        stop = False

        def stopped(self):
            return self.stop

        def update(self, message):
            pass

        def wait(self, seconds):
            last = seen[-1] if seen else None
            if (last == pages[2] and (not collecting or len(visited) == 3)) or (
                last == pages[1] and (end == "wrong_scope" or (end == "stop" and interrupted))
            ):
                self.stop = True
            else:
                clock.sleep(seconds)

    path = tmp_path / "db"
    with closing(open_profiles(path)) as db, db:
        db.execute(
            "INSERT INTO search_list_heads VALUES (?,?,?)", (profile.identity(), '["19"]', 0)
        )
        db.execute(
            "INSERT INTO inspected_posts VALUES (?,?,?,?,?)",
            (profile.identity(), "19", "2026-11-29T09:00:00+09:00", "in_range", 0),
        )
    with browser.new_context() as ctx:
        ctx.route("**/*", serve)
        page = ctx.new_page()

        def run():
            with closing(open_profiles(path)) as db:
                return monitor(
                    db,
                    profile,
                    page,
                    tmp_path,
                    clock.now(),
                    Panel(),
                    now=clock.now,
                    session_only=end == "session_collect",
                    cycle_limit=1 if collecting else None,
                )

        if interrupted:
            first = run()
            assert seen == pages[: 3 if end == "retry" else 2]
            assert first["status"] == ("server_wait" if end == "retry" else "cancelled")
            assert first["pending_candidates"] == 4 and first["unresolved_windows"] == 0
            with closing(open_profiles(path)) as db:
                assert json.loads(
                    db.execute("SELECT posts FROM search_list_heads").fetchone()[0]
                ) == ["19"]
            clock.sleep(600)
            interrupted = False
            seen.clear()
        report = run()
        third = end != "wrong_scope"
        assert seen == pages[: 3 if third else 2]
        assert report["first_list_requests"] == 1
        assert report["max_first_list_interval_seconds"] is None
        assert report["followup_pages"] == 1 and report["third_pages"] == int(third)
        assert report["third_new_candidates"] == (2 if end == "gap" else int(third))
        registered_before_third = 3 if end == "session_collect" else 4
        assert report["pending_candidates"] == (
            registered_before_third + report["third_new_candidates"] - len(visited)
        )
        assert report["unresolved_windows"] == int(end in {"gap", "wrong_scope"})
        status = {"gap": "no_overlap_in_three_pages", "wrong_scope": "no_overlap_in_two_pages"}
        assert report["head_checks"] == {status.get(end, "overlap_on_third"): 1}
        if third:
            assert "셋째 쪽 확인 1회" in summary_ko(report)

        if end == "collect":
            assert visited == ["40", "35", "39"]
            assert report["picture_priority_saved_files"] == report["saved_files"] == 1
            files = list((tmp_path / "saved-images").rglob("third.PNG"))
            assert len(files) == 1 and "post-35" in files[0].parts
        if end == "session_collect":
            assert visited == ["35", "39", "38"]
            assert report["session_post_saved_files"] == report["saved_files"] == 1


@pytest.mark.parametrize("separated", [False, True])
def test_session_baseline_preserves_history_and_recovers_real_gaps(browser, tmp_path, separated):
    from datetime import timedelta

    from test_search_backlog import Panel, seed

    from image_monitor.search_monitor import monitor

    clock = Clock()
    start = clock.now()
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    first = profile.url()
    second = first.replace("page=1", "page=2")
    pages = []
    opened = []
    old = "2026.11.28 23:00:00"
    new = "2026.11.29 09:00:20"

    def serve(route):
        url = route.request.url
        if url not in (first, second):
            opened.append(url)
            route.fulfill(status=404, body="deleted")
            return
        pages.append(url)
        if len(pages) == 1:
            ids = ["30", "29"]
        elif url == first:
            ids = ["33", "32" if separated else "30"]
        else:
            ids = ["32", "31"]
        rows = "".join(
            f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
            f'<a href="/board/view/?id=comic_new6&no={n}">글</a></td>'
            '<td class="gall_writer">닉</td>'
            f'<td class="gall_date" title="{new if n == "33" else old}">09:00</td></tr>'
            for n in ids
        )
        paging = (
            f'<div class="bottom_paging_box"><a href="{second}">2</a></div>' if url == first else ""
        )
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<table class="gall_list">{rows}</table>{paging}',
        )

    with browser.new_context() as ctx, closing(open_profiles(tmp_path / "db")) as db:
        seed(db, profile, start - timedelta(days=2), [7])
        with db:
            db.execute("INSERT INTO search_list_heads VALUES(?,?,1)", (scope, '["12"]'))
            db.execute(
                "INSERT INTO search_unresolved_windows VALUES(?,?,?,?,?)",
                (scope, start.isoformat(), '["1"]', '["12"]', "no_verified_link"),
            )
        ctx.route("**/*", serve)
        out = monitor(
            db,
            profile,
            ctx.new_page(),
            tmp_path,
            start,
            Panel(clock),
            cycle_limit=2,
            session_only=True,
            now=clock.now,
        )
        assert out["status"] == "monitor_completed"
        assert pages == ([first, first, second] if separated else [first, first])
        assert len(opened) == 1 and opened[0].endswith("no=33")
        outcome = "no_overlap_in_two_pages" if separated else "overlap"
        assert out["head_checks"] == {"session_baseline": 1, outcome: 1}
        assert out["new_candidates"] == 1 and out["pending_candidates"] == 1
        assert out["session_filtered_rows"] == (5 if separated else 3)
        assert set(db.execute("SELECT post FROM search_candidates WHERE unavailable=0")) == {("7",)}
        assert db.execute("SELECT posts,unresolved FROM search_list_heads").fetchone() == (
            '["12"]',
            1 + separated,
        )
        recorded = db.execute(
            "SELECT previous_head,current_head FROM search_unresolved_windows ORDER BY rowid"
        ).fetchall()
        assert recorded[0] == ('["1"]', '["12"]')
        assert len(recorded) == out["remaining_gaps"] == 1 + separated
        if separated:
            assert list(map(json.loads, recorded[1])) == [["29", "30"], ["32", "33"]]


@pytest.mark.parametrize("session_only", [False, True])
def test_monitor_shares_post_slots_with_followup_pages(browser, tmp_path, session_only):
    from datetime import timedelta

    from test_search_backlog import Panel, seed

    from image_monitor.configured_search import summary_ko
    from image_monitor.search_monitor import monitor

    clock = Clock()
    start = clock.now()
    clock.sleep(10)
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    base = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    urls = [profile.url().replace("page=1", f"page={n}") for n in range(1, 4)]
    cycles = [
        [[20, 19], [18, 10]],
        [[30], [29], [28, 20]],
        [[40], [39], [38, 30]],
        [[50], [49], [48, 40]],
    ]
    heads, visits = [], []
    stamp = "2026.11.29 09:00:01"

    def serve(route):
        url = route.request.url
        if url.startswith(base):
            visits.append((len(heads), int(url.removeprefix(base))))
            html = (
                f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamp}"></span>'
                '<span class="title_subject">글</span></div><div class="write_div">본문</div>'
            )
        else:
            index = urls.index(url)
            if index == 0:
                heads.append(clock.now())
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{post}</td><td class="gall_tit">'
                f'<a href="{base}{post}">글</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for post in cycles[len(heads) - 1][index]
            )
            html = f'<table class="gall_list">{rows}</table>'
            if index < 2:
                link = f'<a href="{urls[index + 1]}">{index + 2}</a>'
                html += f'<div class="bottom_paging_box">{link}</div>'
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    path = tmp_path / "db"
    with browser.new_context() as ctx, closing(open_profiles(path)) as db:
        seed(db, profile, start - timedelta(days=1), [1, 2, 3])
        with db:
            db.execute("INSERT INTO search_list_heads VALUES(?,?,0)", (scope, '["10"]'))
        ctx.route("**/*", serve)
        report = monitor(
            db,
            profile,
            ctx.new_page(),
            tmp_path,
            start,
            Panel(clock),
            now=clock.now,
            session_only=session_only,
            cycle_limit=4,
        )
    assert report["status"] == "monitor_completed" and report["list_pages"] == 11
    assert report["followup_limited_cycles"] == 3 and report["followup_deferred_picks"] == 5
    assert "본문 확인 5건을 대기열에" in summary_ko(report)
    assert [cycle for cycle, _ in visits] == [1, 1, 2, 3, 4, 4, 4]
    assert report["longest_interval_cycle"] == {
        "cycle_number": 1,
        "list_pages": 2,
        "detail_pages": 2,
        "gap_pages": 0,
    }
    assert report["max_first_list_interval_seconds"] == 240
    assert [(time - heads[0]).total_seconds() for time in heads] == [0, 240, 480, 720]
    assert visits[3][1] == (40 if session_only else 2)
    processed = {post for _, post in visits}
    assert len(processed) == len(visits)
    with closing(open_profiles(path)) as db:
        pending = {
            int(row[0])
            for row in db.execute("SELECT post FROM search_candidates WHERE scope=?", (scope,))
        }
        expected = {1, 2, 3} | {post for pages in cycles for page in pages for post in page}
        assert pending == expected - processed
        assert report["pending_candidates"] == len(pending)
