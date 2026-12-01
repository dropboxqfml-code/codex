"""Walk calendar dates only after a verified end of the gallery's numbered pages."""

import json
from contextlib import closing
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest
from test_configured_search import Clock
from test_date_position import IMAGE, LOOKUP, date_form
from test_date_position_resume import PREFIX, PROFILE
from test_period_empty import gallery
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position
from image_monitor.list_links import build_list_url
from image_monitor.period_scan import _numbered_window_ended
from image_monitor.search_list import inspect_list

PROFILE_DAYS = replace(PROFILE, start="2026-10-30", end="2026-11-01")
DAYS = [PROFILE_DAYS.end, "2026-10-31", PROFILE_DAYS.start]


def url(page, position):
    return build_list_url(
        PROFILE.kind, PROFILE.gallery, PROFILE.keyword, page, position, search_type=PROFILE.search
    )


def row(post, day):
    return (
        f'<tr class="ub-content"><td class="gall_num">{post}</td><td class="gall_tit">'
        f'<a href="{PREFIX}{post}">사진</a></td><td class="gall_writer">닉</td>'
        f'<td class="gall_date" title="{day.replace("-", ".")} 12:00:00">날짜</td></tr>'
    )


def next_window(position="-99999", page=1):
    return f'<a class="search_next" href="{url(page, position)}">다음 검색</a>'


@pytest.mark.parametrize("case", ["walk", "shared", "server_wait", "stop", "changed_previous"])
def test_date_walk(tmp_path, browser, case):
    clock = Clock()
    png = fixture_assets("day walk")["/render-first.png"][1]
    positions = dict(zip(DAYS, ["-1100", "-1000", "-900"], strict=True))
    if case == "shared":
        positions[DAYS[1]] = positions[DAYS[0]]
    posts = {"-1100": [[101], [102], [103], [104]], "-1000": [[104, 95]], "-900": [[85]]}
    if case == "changed_previous":
        posts["-1000"] += [[94], [93], [92]]
    dates = {n: DAYS[0] if n >= 100 else DAYS[1] if n >= 90 else DAYS[2] for n in range(80, 106)}
    lookups, visited = [], []
    hold_lookup = case == "server_wait"
    stop_list = case == "stop"

    def run(*, single=False):
        nonlocal hold_lookup, stop_list
        panel = Panel(clock)
        visited.clear()

        def serve(route):
            nonlocal hold_lookup, stop_list
            target = route.request.url
            if target == PROFILE_DAYS.url():
                html = date_form(PROFILE_DAYS, "G")
            elif target == LOOKUP:
                day = parse_qs(route.request.post_data)["date"][0]
                lookups.append(day)
                if hold_lookup and day == DAYS[1]:
                    hold_lookup = False
                    route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                else:
                    route.fulfill(json={"result": "success", "data": positions[day]})
                return
            elif target == IMAGE:
                route.fulfill(
                    content_type="image/png",
                    body=png,
                    headers={"Content-Disposition": "inline; filename=day.PNG"},
                )
                return
            elif target.startswith(PREFIX):
                day = dates[int(target.removeprefix(PREFIX))].replace("-", ".")
                html = (
                    '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                    f'<span class="gall_date" title="{day} 12:00:00">날짜</span>'
                    '<span class="title_subject">사진</span></div>'
                    f'<div class="write_div"><img src="{IMAGE}"></div>'
                )
            else:
                query = parse_qs(urlsplit(target).query)
                pos, n = query["search_pos"][0], int(query["page"][0])
                assert pos in posts and target == url(n, pos)
                visited.append(n)
                pages = posts[pos]
                back = f'<a href="{url(n - 1, pos)}">{n - 1}</a>' if n > 1 else ""
                adjacent = f'<a href="{url(n + 1, pos)}">{n + 1}</a>' if n < len(pages) else ""
                pager = f"{back}<em>{n}</em>{adjacent}{next_window()}"
                html = gallery("".join(row(p, dates[p]) for p in pages[n - 1]), pager, empty=False)
                if stop_list and n == 4:
                    stop_list = False
                    panel.stop = True
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

        with closing(open_profiles(tmp_path / "store")) as db:
            ctx = browser.new_context()
            try:
                ctx.route("**/*", serve)
                result = scan_date_position(
                    db,
                    PROFILE_DAYS,
                    ctx.new_page(),
                    tmp_path,
                    clock.now(),
                    panel,
                    continue_pages=not single,
                    now=clock.now,
                )
            finally:
                ctx.close()
        assert "부분 확인" in summary_ko(result)
        return result

    assert run()["saved_files"] == 3 and visited == [1, 2, 3]
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("day.PNG")}
    assert len(before) == 3
    turn = run()
    assert visited == [3, 4] and turn["progress"]["next_lookup_date"] == DAYS[1]
    assert lookups == [DAYS[0], DAYS[0]]
    if case == "stop":
        assert turn["status"] == "cancelled" and turn["saved_files"] == 0
    else:
        assert turn["saved_files"] == 1
    if case == "walk":
        assert run(single=True)["target_date"] == DAYS[0] and visited == [1]
    if case == "server_wait":
        assert run()["status"] == "server_wait" and lookups[-1] == DAYS[1] and not visited
        count = len(lookups)
        assert run()["status"] == "waiting" and len(lookups) == count
        clock.sleep(600)
    previous = run()
    assert lookups[-1] == previous["target_date"] == DAYS[1]
    if case in {"shared", "changed_previous"}:
        assert visited == [1, 2, 3] and not previous["progress"].get("resumed")
        if case == "changed_previous":
            posts["-1000"][2] = [91]
            assert run()["progress"]["status"] == "period_restart" and visited == [3]
            assert run()["target_date"] == DAYS[1] and visited == [1, 2, 3]
        previous = run()
        assert visited == [3, 4] and previous["progress"]["resumed"]
    else:
        assert visited == [1]
    assert previous["progress"]["next_lookup_date"] == DAYS[2]
    final = run()
    assert final["target_date"] == DAYS[2] and final["progress"]["date_round_finished"]
    assert "시작일" in summary_ko(final)
    assert run()["target_date"] == DAYS[0] and visited == [1, 2, 3]
    assert set(lookups) == set(DAYS)
    files = list(tmp_path.rglob("day.PNG"))
    assert len(files) == {"shared": 5, "changed_previous": 10}.get(case, 6)
    assert all(p.read_bytes() == png for p in files)
    assert all(p.stat().st_mtime_ns == t for p, t in before.items())
    print(json.dumps({"case": case, "lookup_dates": lookups, "files": len(files)}))


@pytest.mark.parametrize(
    "case",
    [
        "terminal",
        "sprite",
        "jump",
        "back_target",
        "cross_target",
        "control",
        "hidden",
        "missing",
        "duplicate",
    ],
)
def test_date_window_end_markup(browser, case):
    pos = "-12000"
    back = f'<a href="{url(1 if case == "back_target" else 2, pos)}">2</a>'
    end = next_window(page=2 if case == "cross_target" else 1)
    if case == "sprite":
        back = (
            f'<a class="sp_pagingicon page_first" style="display:inline-block;width:12px;'
            f'height:12px;font-size:0" href="{url(1, pos)}">처음</a>' + back
        )
    if case == "missing":
        end = ""
    extra = {
        "duplicate": next_window(),
        "jump": f'<a href="{url(5, pos)}">5</a>',
        "control": "<button>다음</button>",
        "hidden": f'<a hidden href="{url(4, pos)}">4</a>',
    }.get(case, "")
    html = gallery(row(100, DAYS[0]), back + "<em>3</em>" + extra + end, empty=False)
    ctx = browser.new_context()
    try:
        page = ctx.new_page()
        page.route(
            "**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html)
        )
        page.goto(url(3, pos))
        listing = inspect_list(
            page,
            expected_url=url(3, pos),
            observed_at=Clock().now(),
            full_dates=True,
            period_pagination=True,
        )
        assert listing["rows_complete"]
        assert _numbered_window_ended(listing) == (case in {"terminal", "sprite"})
    finally:
        ctx.close()
