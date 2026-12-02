"""Corroborate a dated single page against the gallery's numbered latest pages."""

from contextlib import closing

import pytest
from test_configured_search import Clock
from test_date_position import LOOKUP, date_form
from test_date_position_days import row, url
from test_date_position_resume import PREFIX, PROFILE
from test_date_position_single import LANDING, MARKER, run
from test_period_empty import gallery
from test_search_list import browser as browser

from image_monitor.configured_search import open_profiles, summary_ko


def numbered(current, total):
    return "".join(
        f"<em>{n}</em>" if n == current else f'<a href="{url(n, None)}">{n}</a>'
        for n in range(1, total + 1)
    )


@pytest.mark.parametrize(
    "case",
    [
        "two",
        "three",
        "duplicate",
        "changed_head",
        "missing_older",
        "changed_time",
        "hidden_link",
        "wrong_url",
        "server_wait",
        "four",
    ],
)
def test_compare_numbered_latest_pages(browser, tmp_path, case):
    clock = Clock()
    total = {"three": 3, "hidden_link": 3, "four": 4}.get(case, 2)
    visits, bodies = [], []
    held_once = False
    target = PROFILE.end
    a, b, older = row(101, target), row(102, target), row(99, "2026-11-26")

    def serve(route):
        nonlocal held_once
        u = route.request.url
        if u == LOOKUP:
            route.fulfill(json={"result": "success", "data": "-455"})
            return
        if u == LANDING:
            html = gallery(a + b + older, MARKER, empty=False)
        elif u.startswith(PREFIX):
            assert u in {PREFIX + "101", PREFIX + "102"}
            bodies.append(u)
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                '<span class="title_subject">글</span></div><div class="write_div">글</div>'
            )
        else:
            n = [url(i, None) for i in range(1, total + 1)].index(u) + 1
            visits.append(n)
            pager = numbered(n, total)
            if n == 1:
                rows = row(105, "2026-11-29") + a
                if case == "changed_head" and visits.count(1) > 1:
                    rows += row(106, "2026-11-29")
            elif n == 2:
                if case == "server_wait" and not held_once:
                    held_once = True
                    route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                    return
                rows = b + (older if total == 2 else "")
                if case == "duplicate":
                    rows += a
                if case == "missing_older":
                    rows += row(98, "2026-11-25")
                if case == "changed_time":
                    rows = rows.replace("12:00:00", "12:00:01")
                if case == "hidden_link":
                    pager += "<button hidden>다음</button>"
                if case == "wrong_url":
                    pager = pager.replace(url(1, None), url(3, None))
            else:
                rows = older
            html = gallery(rows, pager, empty=False)
            if n == 1:
                html = date_form(PROFILE, "G", html)
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def turn():
        return run(browser, tmp_path, clock, serve)

    result = turn()
    if case == "server_wait":
        assert result["status"] == "server_wait" and not bodies
        assert turn()["status"] == "waiting" and visits == [1, 2]
        clock.sleep(600)
        visits.clear()
        result = turn()
    good = case in {"two", "three", "server_wait"}
    info = result["progress"]
    assert result["target_date"] == target and result["detail_pages"] == 2 and len(set(bodies)) == 2
    assert "부분 확인" in summary_ko(result)
    if good:
        assert info["date_window_end"] == "latest_numbered_pages"
        assert visits == [*range(1, total + 1), 1] and info["latest_compared_pages"] == visits[:-1]
        assert result["list_pages"] == total + 2 and "최신 목록 전체" in summary_ko(result)
    else:
        assert "next_lookup_date" not in info
        assert visits == ({"four": [1], "changed_head": [1, 2, 1]}.get(case, [1, 2]))
    with closing(open_profiles(tmp_path / "store")) as db:
        assert db.execute(
            "SELECT lookup_day FROM period_lookup_days WHERE scope=?", (PROFILE.identity(),)
        ).fetchone() == (PROFILE.start if good else target,)


@pytest.mark.parametrize(
    "case",
    [
        "two_pages",
        "both_boundaries",
        "reverse_order",
        "second_read_changed",
        "second_read_time",
        "second_read_pager",
        "overlap_time",
        "entire_page",
        "nonadjacent",
        "dated_missing",
        "wait_on_recheck",
    ],
)
def test_verify_overlapping_boundaries(browser, tmp_path, case):
    clock = Clock()
    pages = [[111, 110, 109], [110, 109, 108, 107], [107, 106]]
    if case == "two_pages":
        pages.pop()
    if case == "reverse_order":
        pages[1][:2] = [109, 110]
    if case == "entire_page":
        pages[2] = [108, 107]
    if case == "nonadjacent":
        pages[2].append(111)
    # The dated list includes one post repeated at a page boundary (107).
    days = {n: PROFILE.end if n <= 107 else "2026-11-29" for n in range(106, 112)}
    dated = [n for n in (107, 106) if any(n in page for page in pages)]
    if case == "dated_missing":
        dated.remove(107)
    urls = [url(n + 1, None) for n in range(len(pages))]
    visits, bodies = [], []
    waited = False

    def serve(route):
        nonlocal waited
        target = route.request.url
        if target == LOOKUP:
            route.fulfill(json={"result": "success", "data": "-455"})
            return
        if target == LANDING:
            html = gallery("".join(row(n, days[n]) for n in dated), MARKER, empty=False)
        elif target.startswith(PREFIX):
            bodies.append(int(target.removeprefix(PREFIX)))
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                '<span class="title_subject">글</span></div><div class="write_div">글</div>'
            )
        else:
            number = urls.index(target) + 1
            visits.append(number)
            replay = visits.count(number) == 2
            ids = pages[number - 1].copy()
            pager = numbered(number, len(pages))
            if number == 2 and replay:
                if case == "wait_on_recheck" and not waited:
                    waited = True
                    route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                    return
                if case == "second_read_changed":
                    ids[:2] = reversed(ids[:2])
                if case == "second_read_pager":
                    pager += "<button hidden>다음</button>"
            rows = "".join(row(n, days[n]) for n in ids)
            if number == 2 and (case == "overlap_time" or (replay and case == "second_read_time")):
                rows = rows.replace("12:00:00", "12:00:01", 1)
            html = gallery(rows, pager, empty=False)
            if number == 1:
                html = date_form(PROFILE, "G", html)
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def turn():
        return run(browser, tmp_path, clock, serve)

    result = turn()
    if case == "wait_on_recheck":
        assert result["status"] == "server_wait" and not bodies
        assert turn()["status"] == "waiting" and visits == [1, 2, 3, 3, 2]
        clock.sleep(600)
        visits.clear()
        result = turn()
    ok = case in {"two_pages", "both_boundaries", "wait_on_recheck"}
    progress = result["progress"]
    if ok:
        seq = list(range(1, len(pages) + 1))
        assert visits == seq + seq[::-1]
        assert progress["latest_overlap_verified"] and progress["next_lookup_date"] == PROFILE.start
        assert "역순" in summary_ko(result)
    else:
        assert "next_lookup_date" not in progress and "latest_overlap_verified" not in progress
    assert sorted(bodies) == sorted(dated) and result["detail_pages"] == len(dated)
    with closing(open_profiles(tmp_path / "store")) as db:
        assert db.execute("SELECT lookup_day FROM period_lookup_days").fetchone() == (
            PROFILE.start if ok else PROFILE.end,
        )
