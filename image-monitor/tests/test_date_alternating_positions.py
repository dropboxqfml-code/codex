"""Date lookups can alternate between two valid multi-page positions on one day."""

from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
from test_configured_search import Clock
from test_date_position import LOOKUP
from test_date_position_days import next_window, row, url
from test_date_position_resume import PREFIX, PROFILE
from test_date_position_unlisted import NEWER, OLDER, head
from test_period_empty import gallery
from test_search_backlog import Panel
from test_search_list import browser as browser

from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position

A, B, C = "-455", "-808", "-999"


@pytest.mark.parametrize(
    "case", ["finish", "wait", "stop", "changed", "third", "third_wait", "race", "wrap"]
)
def test_alternating_positions(browser, tmp_path, case):
    clock = Clock()
    path = tmp_path / "db"
    day = PROFILE.start if case == "wrap" else PROFILE.end
    with closing(open_profiles(path)) as db, db:
        db.execute("INSERT INTO period_lookup_days VALUES(?,?)", (PROFILE.identity(), day))
    visits, bodies, lookups = [], [], []
    observed = set()

    def serve(route):
        target = route.request.url
        if target == LOOKUP:
            lookups.append(parse_qs(route.request.post_data)["date"][0])
            route.fulfill(json={"result": "success", "data": cursor})
            return
        if target == PROFILE.url():
            html = head(NEWER + OLDER)
        elif target.startswith(PREFIX):
            bodies.append(int(target.removeprefix(PREFIX)))
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                '<span class="title_subject">글</span></div><div class="write_div">글</div>'
            )
        else:
            query = parse_qs(urlsplit(target).query)
            n = int(query["page"][0])
            assert target == url(n, cursor)
            visits.append(n)
            if fault in {"wait", "third_wait"}:
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                return
            if fault == "race":
                with closing(open_profiles(path)) as db, db:
                    db.execute("UPDATE period_scan_progress SET search_pos='-1234'")
            panel.stop = fault == "stop"
            post = {A: 101, B: 201, C: 301}[cursor] + n
            if fault == "changed":
                post += 1000
            observed.update((post, 90))
            nav = "".join(
                f'<a href="{url(i, cursor)}">{i}</a>' if i != n else f"<em>{n}</em>"
                for i in range(1, 8)
            )
            html = gallery(row(post, day) + row(90, day), nav + next_window(), empty=False)
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run(position, expected_pages, issue=None):
        nonlocal cursor, fault, panel
        visits.clear()
        cursor, fault, panel = position, issue, Panel(clock)
        with closing(open_profiles(path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            result = scan_date_position(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                panel,
                continue_pages=True,
                now=clock.now,
            )
        assert visits == expected_pages
        return result

    cursor = fault = panel = None
    run(A, [1, 2, 3])
    run(B, [1, 2, 3])
    if case == "third":
        run(C, [1, 2, 3])
        assert run(B, [3, 4, 5])["progress"]["returning_position_page"] == 3
        assert run(A, [1, 2, 3])["progress"]["date_position_changed"]
    elif case == "changed":
        assert run(A, [3], case)["progress"]["status"] == "period_restart"
        assert run(B, [3, 4, 5])["progress"]["resumed"]
        run(A, [1, 2, 3])
    elif case == "race":
        assert run(A, [3], case)["progress"]["status"] == "period_restart"
        with closing(open_profiles(path)) as db:
            assert db.execute("SELECT search_pos FROM period_scan_progress").fetchone() == (
                "-1234",
            )
        return
    else:
        if case in {"third_wait", "wait"}:
            position, n = (C, 1) if case == "third_wait" else (A, 3)
            assert run(position, [n], case)["status"] == "server_wait"
            assert run(B, [])["status"] == "waiting"
            clock.sleep(600)
        if case == "stop":
            assert run(A, [3], case)["status"] == "cancelled"
        resumed = run(A, [3, 4, 5])
        assert resumed["progress"]["resumed"]
        if case not in {"wait", "stop"}:
            assert "저장된 3쪽" in summary_ko(resumed)
        run(B, [3, 4, 5])
        final = run(A, [5, 6, 7])
        next_day = PROFILE.end if day == PROFILE.start else PROFILE.start
        assert final["progress"]["next_lookup_date"] == next_day
        with closing(open_profiles(path)) as db:
            assert db.execute("SELECT lookup_day FROM period_lookup_days").fetchone() == (next_day,)
            assert not db.execute("SELECT * FROM period_scan_progress").fetchall()
    assert set(lookups) == {day}
    assert sorted(bodies) == sorted(observed)
