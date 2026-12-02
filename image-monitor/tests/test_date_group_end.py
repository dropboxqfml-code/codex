"""A fixed final strip must survive reopen and a second observation before changing date."""

import json
from contextlib import closing
from urllib.parse import parse_qs

import pytest
from test_configured_search import Clock
from test_date_group_edge import POSITION, pager, posts
from test_date_position import LOOKUP, date_form
from test_date_position_days import row, url
from test_date_position_resume import PREFIX, PROFILE
from test_period_empty import gallery
from test_search_backlog import Panel
from test_search_list import browser as browser

from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position


@pytest.mark.parametrize(
    "case",
    [
        "fixed_tail",
        "duplicate_arrows",
        "stop_at_end",
        "stop_on_confirm",
        "wait",
        "previous_time",
        "end_order",
        "window",
        "missing_control",
        "concurrent",
        "wrap",
    ],
)
def test_final_group(browser, tmp_path, case):
    size = 16 if case == "duplicate_arrows" else 71
    start = 63 if case == "fixed_tail" else size - 1
    clock = Clock()
    path = tmp_path / "db"
    scope = PROFILE.identity()
    day = PROFILE.start if case == "wrap" else PROFILE.end
    key = json.dumps(["date_position", scope] + ([day] if day != PROFILE.end else []))
    with closing(open_profiles(path)) as db, db:
        db.execute("INSERT INTO period_lookup_days VALUES(?,?)", (scope, day))
        checkpoint = dict(
            scoped_boundary=list(map(str, posts(start))), next_url=url(start + 1, POSITION)
        )
        db.execute(
            "INSERT INTO period_scan_progress VALUES(?,?,?,?,?)",
            (key, start, POSITION, json.dumps(checkpoint), "[]"),
        )
    urls = {url(n, POSITION): n for n in range(1, size + 1)}
    visits, bodies, days = [], [], []
    panel = None
    confirming = False
    fault = True

    def serve(route):
        u = route.request.url
        if u == LOOKUP:
            days.append(parse_qs(route.request.post_data)["date"][0])
            route.fulfill(json={"result": "success", "data": POSITION})
            return
        if u == PROFILE.url():
            html = date_form(PROFILE, "G")
        elif u.startswith(PREFIX):
            bodies.append(int(u.removeprefix(PREFIX)))
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                '<span class="title_subject">글</span></div><div class="write_div">글</div>'
            )
        else:
            n = urls[u]
            visits.append(n)
            ids = posts(n)
            nav = pager(n, size=size, last=size)
            if n == size and not confirming and case == "stop_at_end":
                panel.stop = True
            if n == size and confirming and fault:
                if case == "wait":
                    route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                    return
                if case == "stop_on_confirm":
                    panel.stop = True
                if case == "window":
                    nav = pager(n, size=size, last=size, window="-888")
                if case == "missing_control":
                    nav = nav.split('<a class="search_next"')[0]
                if case == "end_order":
                    ids.reverse()
                if case == "concurrent":
                    with closing(open_profiles(path)) as db, db:
                        db.execute("UPDATE period_scan_progress SET search_pos='-222'")
            rows = "".join(row(i, day if n == size else "2026-11-25") for i in ids)
            if confirming and n == size - 1 and case == "previous_time":
                rows = rows.replace("12:00:00", "12:00:01", 1)
            html = gallery(rows, nav, empty=False)
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run():
        nonlocal panel
        panel = Panel(clock)
        visits.clear()
        with closing(open_profiles(path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            r = scan_date_position(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                panel,
                continue_pages=True,
                now=clock.now,
            )
        assert len(visits) <= 3
        return r

    def state():
        with closing(open_profiles(path)) as db:
            return (
                db.execute("SELECT lookup_day FROM period_lookup_days").fetchone()[0],
                db.execute("SELECT search_pos,boundary FROM period_scan_progress").fetchone(),
            )

    pairs = []
    for _ in range(12):
        r = run()
        info = r["progress"]
        if pair := info.get("rechecked_group_pages"):
            pairs.append(pair)
        if info.get("group_end_pending"):
            assert info["group_end_pending"] == [size - 1, size]
            assert "다음 검색 링크" in summary_ko(r) or r["status"] == "cancelled"
            break
    else:
        pytest.fail("Final checkpoint was never reached")
    if case == "fixed_tail":
        assert [64, 65] in pairs
    if case == "stop_at_end":
        assert r["status"] == "cancelled" and not bodies
    saved = state()
    assert saved[0] == day and json.loads(saved[1][1])["confirm_group_end"]
    confirming = True
    r = run()
    if case in ("wait", "stop_on_confirm"):
        assert (
            r["status"] == ("server_wait" if case == "wait" else "cancelled") and state() == saved
        )
        if case == "wait":
            assert run()["status"] == "waiting" and not visits
            clock.sleep(600)
        fault = False
        r = run()
    info = r["progress"]
    if case in {"end_order", "window", "missing_control", "previous_time", "concurrent"}:
        assert "next_lookup_date" not in info and state()[0] == day
        if case == "concurrent":
            assert state()[1][0] == "-222"
        else:
            assert info["status"] == "period_restart" and state()[1] is None
    else:
        expected = PROFILE.end if day == PROFILE.start else PROFILE.start
        assert visits == [size - 1, size] and state() == (expected, None)
        assert (
            info["date_window_end"] == "confirmed_group_end"
            and info["next_lookup_date"] == expected
        )
        assert info["date_round_finished"] == (day == PROFILE.start)
        run()
        assert days[-1] == expected and visits[0] == 1
    assert sorted(bodies) == posts(size)
