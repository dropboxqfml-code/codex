"""Resume an observed fifteen-number date-search strip after it shifts one place."""

import json
from contextlib import closing

import pytest
from test_configured_search import Clock
from test_date_position import LOOKUP, date_form
from test_date_position_days import row, url
from test_date_position_resume import PREFIX, PROFILE
from test_period_empty import gallery
from test_search_backlog import Panel
from test_search_list import browser as browser

from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position

POSITION = "-455"


def pager(number, *, window="-999", jump=None, last=71, size=71, bad_label=False):
    start = max(1, min(number - 7, size - 14))

    def arrow(role, label, n):
        return f'<a class="sp_pagingicon page_{role}" href="{url(n, POSITION)}">{label}</a>'

    links = []
    if start > 1:
        links += [arrow("first", "처음", 1), arrow("prev", "이전", max(1, number - 15))]
    for n in range(start, start + 15):
        target = n + 1 if bad_label and n == start + 3 else n
        links.append(
            f"<em>{n}</em>" if n == number else f'<a href="{url(target, POSITION)}">{n}</a>'
        )
    if start < size - 14:
        links += [arrow("next", "다음", jump or min(number + 15, size)), arrow("end", "끝", last)]
    links.append(f'<a class="search_next" href="{url(1, window)}">다음 검색</a>')
    return "".join(links)


def posts(n):
    return [2000 + 2 * n, 2001 + 2 * n]


@pytest.mark.parametrize(
    "case",
    [
        "stable",
        "from_head",
        "previous_order",
        "previous_time",
        "previous_jump",
        "anchor_time",
        "bad_label",
        "window_changed",
        "last_changed",
        "wait",
        "stop",
        "concurrent",
    ],
)
def test_group_boundary(browser, tmp_path, case):
    path = tmp_path / "db"
    clock = Clock()
    key = json.dumps(["date_position", PROFILE.identity()])
    if case != "from_head":
        # Earlier versions only saved the post numbers and the adjacent destination.
        with closing(open_profiles(path)) as db, db:
            checkpoint = dict(scoped_boundary=list(map(str, posts(14))), next_url=url(15, POSITION))
            db.execute(
                "INSERT INTO period_scan_progress VALUES(?,?,?,?,?)",
                (key, 14, POSITION, json.dumps(checkpoint), "[]"),
            )
    mutate = False
    visits, bodies = [], []
    urls = {url(n, POSITION): n for n in range(1, 72)}

    def serve(route):
        u = route.request.url
        if u == LOOKUP:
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
            if mutate and n == 15 and case == "previous_order":
                ids.reverse()
            rows = "".join(row(i, PROFILE.end if n == 15 else "2026-11-25") for i in ids)
            if mutate and (n, case) in [(15, "previous_time"), (16, "anchor_time")]:
                rows = rows.replace("12:00:00", "12:00:01", 1)
            if mutate and n == 16 and case == "wait":
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                return
            if mutate and n == 15 and case == "stop":
                panel.stop = True
            if mutate and n == 15 and case == "concurrent":
                with closing(open_profiles(path)) as db, db:
                    db.execute("UPDATE period_scan_progress SET search_pos='-777'")
                ids.reverse()
                rows = "".join(row(i, PROFILE.end) for i in ids)
            html = gallery(
                rows,
                pager(
                    n,
                    window="-888" if mutate and case == "window_changed" and n == 17 else "-999",
                    jump=40 if mutate and n == 15 and case == "previous_jump" else None,
                    last=72 if mutate and n == 17 and case == "last_changed" else 71,
                    bad_label=mutate and n == 15 and case == "bad_label",
                ),
                empty=False,
            )
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def turn():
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

    panel = None
    for _ in range(20):
        r = turn()
        assert r["progress"]["status"] == "period_page_limit"
        if visits[-1] == 16:
            break
    else:
        pytest.fail("Did not cross into the shifted strip")
    with closing(open_profiles(path)) as db:
        saved = db.execute(
            "SELECT boundary FROM period_scan_progress WHERE scope=?", (key,)
        ).fetchone()[0]
        assert json.loads(saved)["previous_group"]["page"] == 15
    mutate = True
    r = turn()
    if case in {"wait", "stop"}:
        assert r["status"] == ("server_wait" if case == "wait" else "cancelled")
        if case == "wait":
            assert turn()["status"] == "waiting" and not visits
            clock.sleep(600)
        with closing(open_profiles(path)) as db:
            assert db.execute("SELECT boundary FROM period_scan_progress").fetchone() == (saved,)
        mutate = False
        r = turn()
    info = r["progress"]
    if case in {"stable", "from_head", "wait", "stop"}:
        assert info["rechecked_group_pages"] == [15, 16] and visits == [15, 16, 17]
        assert "경계의 15·16쪽" in summary_ko(r)
    else:
        assert info["status"] == "period_restart" and "next_lookup_date" not in info
        expected = (
            [15, 16, 17]
            if case in {"window_changed", "last_changed"}
            else [15, 16]
            if case == "anchor_time"
            else [15]
        )
        assert visits == expected
    with closing(open_profiles(path)) as db:
        assert db.execute("SELECT lookup_day FROM period_lookup_days").fetchone() == (PROFILE.end,)
        if case == "concurrent":
            assert db.execute("SELECT search_pos FROM period_scan_progress").fetchone() == ("-777",)
    assert sorted(bodies) == posts(15)
