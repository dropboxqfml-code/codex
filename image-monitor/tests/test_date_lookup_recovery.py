"""Keep a final pair recoverable while the gallery's lookup position fluctuates."""

import json
from contextlib import closing
from urllib.parse import parse_qs

import pytest
from test_configured_search import Clock
from test_date_group_edge import POSITION, pager, posts
from test_date_position import LOOKUP
from test_date_position_days import next_window, row, url
from test_date_position_resume import PREFIX, PROFILE
from test_date_position_unlisted import NEWER, NO_POSITION, OLDER, head
from test_period_empty import gallery
from test_search_backlog import Panel
from test_search_list import browser as browser

from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "invalid",
        "wait",
        "partial",
        "missing_table",
        "stop",
        "unverified_end",
        "replace",
        "return_after_replace",
        "return_after_partial",
        "verified_end",
        "concurrent_replace",
        "concurrent_day",
    ],
)
def test_lookup_before_final_pair(browser, tmp_path, case):
    clock = Clock()
    path = tmp_path / "db"
    scope = PROFILE.identity()
    key = json.dumps(["date_position", scope])
    other = "-808"
    visits, bodies, days = [], [], []
    old_urls = {url(n, POSITION): n for n in [70, 71]}
    with closing(open_profiles(path)) as db, db:
        db.execute(
            "INSERT INTO period_scan_progress VALUES(?,?,?,?,?)",
            (
                key,
                70,
                POSITION,
                json.dumps(
                    dict(scoped_boundary=list(map(str, posts(70))), next_url=url(71, POSITION))
                ),
                "[]",
            ),
        )

    def read_state():
        with closing(open_profiles(path)) as db:
            (day,) = db.execute(
                "SELECT lookup_day FROM period_lookup_days WHERE scope=?", (scope,)
            ).fetchone()
            saved = db.execute(
                "SELECT page,search_pos,boundary,previous_windows"
                " FROM period_scan_progress WHERE scope=?",
                (key,),
            ).fetchone()
            return day, saved

    def serve(route):
        target = route.request.url
        if target == PROFILE.url():
            html = head(NEWER + OLDER)
        elif target == LOOKUP:
            days.append(parse_qs(route.request.post_data)["date"][0])
            reply = {"result": "success", "data": POSITION}
            if phase in {"probe", "continue_new"}:
                reply = {"empty": NO_POSITION, "invalid": {"result": "fail"}}.get(
                    case, {"result": "success", "data": other}
                )
            if phase == "empty":
                reply = NO_POSITION
            route.fulfill(json=reply)
            return
        elif target in old_urls:
            n = old_urls[target]
            visits.append((POSITION, n))
            panel.stop = phase == "setup" and n == 71
            rows = "".join(row(p, PROFILE.end if n == 71 else "2026-11-25") for p in posts(n))
            if phase == "partial_return" and n == 70:
                rows += row(500, PROFILE.end).replace(PREFIX + "500", PREFIX + "501")
            html = gallery(rows, pager(n), empty=False)
        elif target.startswith(PREFIX):
            bodies.append(int(target.removeprefix(PREFIX)))
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                '<span class="title_subject">글</span></div><div class="write_div">글</div>'
            )
        else:
            assert phase in {"probe", "continue_new"}
            n = 1 if target == url(1, other) else 2
            assert target == url(n, other)
            visits.append((other, n))
            if case == "wait" or (n == 2 and phase == "probe"):
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                return
            panel.stop = case == "stop"
            rows = row(posts(71)[0], PROFILE.end)
            nav = "<em>1</em>"
            if case in {
                "replace",
                "return_after_replace",
                "return_after_partial",
                "concurrent_replace",
            }:
                nav += f'<a href="{url(2, other)}">2</a>'
            if n == 2:
                nav = f'<a href="{url(1, other)}">1</a><em>2</em>' + next_window()
            if case == "partial":
                rows += row(500, PROFILE.end).replace(PREFIX + "500", PREFIX + "501")
            if case in {"verified_end", "stop", "concurrent_day"}:
                rows = NEWER + OLDER
            if case in {"concurrent_replace", "concurrent_day"}:
                with closing(open_profiles(path)) as db, db:
                    if case == "concurrent_replace":
                        db.execute(
                            "UPDATE period_scan_progress SET search_pos='-333' WHERE scope=?",
                            (key,),
                        )
                    else:
                        db.execute(
                            "UPDATE period_lookup_days SET lookup_day=? WHERE scope=?",
                            (PROFILE.start, scope),
                        )
            html = (
                "<article>?</article>"
                if case == "missing_table"
                else gallery(rows, nav, empty=False)
            )
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run(stage):
        nonlocal phase, panel
        phase, panel = stage, Panel(clock)
        visits.clear()
        with closing(open_profiles(path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            return scan_date_position(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                panel,
                continue_pages=True,
                now=clock.now,
            )

    phase = panel = None
    first = run("setup")
    assert first["status"] == "cancelled" and first["progress"]["group_end_pending"] == [70, 71]
    original = read_state()
    assert original[0] == PROFILE.end and original[1][:2] == (71, POSITION) and not bodies
    result = run("probe")
    if case in {"replace", "return_after_replace", "return_after_partial"}:
        assert visits == [(other, 1), (other, 2)] and result["status"] == "server_wait"
        assert read_state()[1][:2] == (1, other) and not bodies
        clock.sleep(600)
        if case in {"return_after_replace", "return_after_partial"}:
            if case == "return_after_partial":
                assert run("partial_return")["status"] == "partial_page"
                assert visits == [(POSITION, 70)]
            assert run("empty")["held_group_end"] == [70, 71] and not visits
            resumed = run("recover")
            assert visits == [(POSITION, 70), (POSITION, 71)]
            assert resumed["progress"]["rechecked_group_pages"] == [70, 71]
            if case == "return_after_replace":
                assert resumed["progress"]["returning_position_page"] == 71
            assert read_state() == (PROFILE.start, None) and sorted(bodies) == posts(71)
            return
        resumed = run("continue_new")
        assert resumed["progress"]["resumed"] and visits == [(other, 1), (other, 2)]
        assert read_state() == (PROFILE.start, None) and sorted(bodies) == posts(71)
        return
    if case == "verified_end":
        assert visits == [(other, 1)] and result["progress"]["date_window_end"] == "single_page"
        assert read_state() == (PROFILE.start, None) and sorted(bodies) == posts(71)
        return
    if case in {"concurrent_replace", "concurrent_day"}:
        assert result["progress"]["status"] == "period_restart"
        day, saved = read_state()
        if case == "concurrent_day":
            assert day == PROFILE.start and saved == original[1]
        else:
            assert day == PROFILE.end and saved[1] == "-333"
        return
    if case == "empty":
        assert result["held_group_end"] == [70, 71] and not visits and sorted(bodies) == posts(71)
        result = run("probe")
        assert result["detail_pages"] == 0 and result["status"] == "date_position_unconfirmed"
        assert "70·71쪽 재확인 기록" in summary_ko(result)
    elif case == "invalid":
        assert result["status"] == "date_position_unconfirmed" and not visits and not bodies
    elif case == "unverified_end":
        assert result["progress"]["status"] == "period_unconfirmed" and visits == [(other, 1)]
    else:
        expected = {
            "wait": "server_wait",
            "partial": "partial_page",
            "missing_table": "list_requires_review",
            "stop": "cancelled",
        }
        assert result["status"] == expected[case] and visits == [(other, 1)] and not bodies
        if case == "wait":
            assert run("probe")["status"] == "waiting" and not visits
            clock.sleep(600)
    assert read_state() == original
    resumed = run("recover")
    assert visits == [(POSITION, 70), (POSITION, 71)]
    assert resumed["progress"]["date_window_end"] == "confirmed_group_end"
    assert read_state() == (PROFILE.start, None) and sorted(bodies) == posts(71)
    assert set(days) == {PROFILE.end}
