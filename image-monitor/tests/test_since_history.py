"""Resume dated history while monitoring the current gallery results in Chrome."""

import json
from contextlib import closing
from itertools import pairwise

import pytest
from test_configured_search import Clock
from test_search_backlog import Panel
from test_search_list import open_test_browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.list_links import build_list_url
from image_monitor.search_monitor import monitor

PROFILE = SearchProfile.parse(DEFAULTS | {"mode": "since", "start": "2026-11-27"})
HEAD = PROFILE.url()
SECOND = build_list_url(PROFILE.kind, PROFILE.gallery, PROFILE.keyword, 2)
ARCHIVE = HEAD + "&search_pos=-20000"
POST = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
PICTURE = "https://images.example/since.png"
STAMPS = {
    "76": "2026.11.28 10:00:00",
    "70": "2026.11.27 00:00:00",
    "79": "2026.11.26 23:59:59",
    "81": "2026.11.28 12:00:00",
    "82": "2026.11.28 12:05:00",
    "83": "2026.11.29 09:00:05",
    "100": "2026.11.29 09:00:00",
    "101": "2026.11.29 09:03:00",
    "102": "2026.11.29 09:06:00",
}


def listing(posts, links):
    rows = "".join(
        f'<tr class="ub-content"><td class="gall_num">{n}</td>'
        f'<td class="gall_tit"><a href="{POST}{n}">사진</a></td><td class="gall_writer">닉</td>'
        f'<td class="gall_date" title="{STAMPS[n]}">날짜</td></tr>'
        for n in posts
    )
    return f'<table class="gall_list">{rows}</table><div class="bottom_paging_box">{links}</div>'


@pytest.mark.parametrize(
    "case",
    [
        "resume",
        "changed",
        "changed_route",
        "server_wait",
        "slow_history",
        "slow_post",
        "session_only",
        "continuous",
        "competing_retry",
        "history_review",
    ],
)
def test_since_monitor_history(tmp_path, case):
    clock = Clock()
    png = fixture_assets("since")["/render-first.png"][1]
    requests = []
    times = []
    run_number = 0
    panel = None

    def serve(route):
        url = route.request.url
        if url == PICTURE:
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": "inline; filename=since.PNG"},
            )
            return
        times.append(clock.now())
        if url == HEAD:
            requests.append("head")
            posts = ["100"] if requests.count("head") == 1 else ["101", "100"]
            html = listing(posts, f'<a href="{SECOND}">2</a>')
        elif url == SECOND:
            requests.append("page2")
            if run_number == 1 and case not in {"continuous", "history_review", "competing_retry"}:
                panel.stop = True
            if run_number == 2 and case == "slow_history":
                clock.sleep(125)
            posts = ["82", "79"] if case == "changed" and run_number > 1 else ["81", "79"]
            cursor = ARCHIVE + "0" if case == "changed_route" and run_number > 1 else ARCHIVE
            html = listing(posts, f'<a href="{cursor}">다음 검색</a>')
            if case == "history_review":
                html = "<main>확인할 목록 없음</main>"
        elif url in {ARCHIVE, ARCHIVE + "0"}:
            requests.append("archive")
            if case == "server_wait" and run_number == 2:
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                return
            # 83 is after the original monitor start but before the restart.
            html = listing(["70", "83"], "<em>1</em>")
        elif url.startswith(POST):
            n = url.removeprefix(POST)
            requests.append(n)
            if run_number == 1 and case == "slow_post":
                clock.sleep(90)
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{STAMPS[n]}">날짜</span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div"><img src="{PICTURE}"></div>'
            )
        else:
            requests.append("unexpected")
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run(cycles=1, *, session_only=False):
        nonlocal panel, run_number
        panel = Panel(clock)
        run_number += 1
        start = len(requests)
        with closing(open_profiles(tmp_path / "db")) as db, open_test_browser() as browser:
            ctx = browser.new_context()
            ctx.route("**/*", serve)
            result = monitor(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                panel,
                cycle_limit=cycles,
                session_only=session_only,
                now=clock.now,
                post_timer=lambda: clock.now().timestamp(),
            )
        return result, requests[start:]

    if case == "competing_retry":
        with closing(open_profiles(tmp_path / "db")) as db, db:
            db.execute(
                "INSERT INTO search_candidates"
                "(scope,post,first_seen,uncertain,attempts,retry_after_utc) "
                "VALUES(?,?,?,?,?,?)",
                (PROFILE.identity(), "76", clock.now().isoformat(), 1, 1, clock.now().isoformat()),
            )
        completed, route = run(2)
        assert route == ["head", "100", "page2", "head", "76", "101", "81"]
        assert completed["due_retry_completed"] == 1 and completed["pending_candidates"] == 0
        assert completed["saved_files"] == 4 and completed["first_list_requests"] == 2
        print(json.dumps({"case": case, "visits": route, "saved": completed["saved_files"]}))
        return
    if case == "continuous":
        completed, route = run(5)
        assert completed["status"] == "monitor_completed"
        assert route == [
            "head",
            "100",
            "page2",
            "head",
            "101",
            "81",
            "head",
            "head",
            "page2",
            "archive",
            "head",
            "70",
        ]
        assert completed["list_pages"] == 8 and completed["history_pages"] == 3
        assert completed["saved_files"] == 4 and completed["pending_candidates"] == 0
        assert completed["last_history_turn"]["resumed"]
        assert completed["max_first_list_interval_seconds"] <= 240
        assert all((b - a).total_seconds() >= 60 for a, b in pairwise(times))
        print(
            json.dumps(
                {
                    "case": case,
                    "visits": route,
                    "saved": completed["saved_files"],
                    "pending": completed["pending_candidates"],
                }
            )
        )
        return
    if case == "history_review":
        completed, route = run(2)
        assert route == ["head", "100", "page2", "head", "101"]
        assert completed["status"] == "monitor_completed" and completed["saved_files"] == 2
        assert completed["last_history_turn"]["status"] == "list_requires_review"
        assert "과거 범위는 부분 확인" in summary_ko(completed)
        print(json.dumps({"case": case, "visits": route, "saved": completed["saved_files"]}))
        return

    first, route = run(session_only=case == "session_only")
    initial_file = next(tmp_path.rglob("since.PNG"))
    saved_time = initial_file.stat().st_mtime_ns
    if case in {"session_only", "slow_post"}:
        assert first["status"] == "monitor_completed" and route == ["head", "100"]
        assert "last_history_turn" not in first
        assert first["slow_post_yields"] == int(case == "slow_post")
        print(json.dumps({"case": case, "visits": route, "saved": first["saved_files"]}))
        return
    assert first["status"] == "cancelled" and route == ["head", "100", "page2"]
    assert (
        first["history_pages"]
        == first["history_new_candidates"]
        == first["pending_candidates"]
        == 1
    )
    assert first["saved_files"] == 1 and first["list_pages"] == 2

    second, route = run()
    assert route[:3] == ["head", "101", "page2"]
    second_history = second["last_history_turn"]
    if case in {"changed", "changed_route"}:
        assert route == ["head", "101", "page2"] and second_history["status"] == "period_restart"
        assert second["pending_candidates"] == (2 if case == "changed" else 1)
        assert "첫 쪽부터" in summary_ko(second)
        again, route = run()
        assert route[0] == "head" and route[-1] == "page2"
        assert not again["last_history_turn"].get("resumed")
    elif case == "server_wait":
        assert second["status"] == "server_wait" and route[-1] == "archive"
        assert second["http_status"] == 429 and "HTTP 429" in summary_ko(second)
        held, route = run()
        assert held["status"] == "waiting" and not route
        clock.sleep(600)
    elif case == "slow_history":
        assert route == ["head", "101", "page2"]
        assert second_history["resumed"] and second_history["status"] == "period_page_limit"
    else:
        assert route == ["head", "101", "page2", "archive"]
        assert second_history["resumed"] and second_history["status"] == "period_unconfirmed"

    finish, route = run(2)
    assert finish["status"] == "monitor_completed" and route[0] == "head"
    assert finish["pending_candidates"] == 0 and "과거 목록 추가 요청" in summary_ko(finish)
    expected = {"100", "101", "81", "70"} | ({"82"} if case == "changed" else set())
    files = list(tmp_path.rglob("since.PNG"))
    assert {p.parent.parent.name for p in files} == {f"post-{n}" for n in expected}
    assert (
        all(p.read_bytes() == png for p in files) and initial_file.stat().st_mtime_ns == saved_time
    )
    assert {x: requests.count(x) for x in STAMPS} == {x: int(x in expected) for x in STAMPS}
    assert all((b - a).total_seconds() >= 60 for a, b in pairwise(times))
    print(
        json.dumps(
            {
                "case": case,
                "resume_status": second_history["status"],
                "visits": requests,
                "files": len(files),
                "pending": finish["pending_candidates"],
                "first_file_preserved": True,
            }
        )
    )
