"""A gallery showing only page one can corroborate the date lookup with its latest results."""

import json
from contextlib import closing
from urllib.parse import parse_qs

import pytest
from test_configured_search import Clock
from test_date_position import IMAGE, LOOKUP, date_form
from test_date_position_days import row, url
from test_date_position_resume import PREFIX, PROFILE
from test_period_empty import SURVEY, gallery
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position

MARKER = "<em>1</em>"
LANDING = url(1, "-455")


def run(browser, tmp_path, clock, serve, *, continue_pages=True):
    with closing(open_profiles(tmp_path / "store")) as db, browser.new_context() as ctx:
        ctx.route("**/*", serve)
        return scan_date_position(
            db,
            PROFILE,
            ctx.new_page(),
            tmp_path,
            clock.now(),
            Panel(clock),
            continue_pages=continue_pages,
            now=clock.now,
        )


def test_same_populated_page_walks_across_shared_position(browser, tmp_path):
    clock = Clock()
    days, bodies = [], []
    png = fixture_assets("single page")["/render-first.png"][1]
    new, old = row(81, PROFILE.end), row(80, "2026-11-26")
    head = date_form(PROFILE, "G", gallery(new + SURVEY + old, MARKER, empty=False))
    landed = gallery(old + new, "<!-- page --> " + MARKER, empty=False)

    def serve(route):
        target = route.request.url
        if target == LOOKUP:
            days.append(parse_qs(route.request.post_data)["date"][0])
            if days[-1] == PROFILE.start and days.count(PROFILE.start) == 1:
                route.fulfill(json={"result": "success", "data": None})
                return
            route.fulfill(json={"result": "success", "data": "-455"})
            return
        if target == IMAGE:
            route.fulfill(
                content_type="image/png",
                headers={"Content-Disposition": "inline; filename=single.PNG"},
                body=png,
            )
            return
        if target == PREFIX + "81":
            bodies.append(target)
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div"><img src="{IMAGE}"></div>'
            )
        else:
            html = {PROFILE.url(): head, LANDING: landed}[target]
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    first = run(browser, tmp_path, clock, serve)
    assert first["progress"]["date_window_end"] == "single_page"
    assert first["progress"]["next_lookup_date"] == PROFILE.start
    assert first["saved_files"] == first["new_candidates"] == first["before_start"] == 1
    assert "글번호가 일치" in summary_ko(first) and "부분 확인" in summary_ko(first)
    [saved] = tmp_path.rglob("single.PNG")
    mtime = saved.stat().st_mtime_ns

    single = run(browser, tmp_path, clock, serve, continue_pages=False)
    assert single["target_date"] == PROFILE.end and "progress" not in single
    pending = run(browser, tmp_path, clock, serve)
    assert (
        pending["target_date"] == PROFILE.start and pending["status"] == "date_position_unconfirmed"
    )
    assert pending["list_pages"] == 1 and pending["detail_pages"] == 0
    earlier = run(browser, tmp_path, clock, serve)
    assert earlier["progress"]["date_round_finished"] and earlier["saved_files"] == 0
    assert earlier["progress"]["next_lookup_date"] == PROFILE.end
    again = run(browser, tmp_path, clock, serve)
    assert again["target_date"] == PROFILE.end and again["new_candidates"] == 0
    assert days == [PROFILE.end, PROFILE.end, PROFILE.start, PROFILE.start, PROFILE.end]
    assert bodies == [PREFIX + "81"] and saved.read_bytes() == png
    assert saved.stat().st_mtime_ns == mtime
    print(json.dumps({"lookup_dates": days, "detail_pages": len(bodies), "saved": 1}))


@pytest.mark.parametrize(
    "case",
    [
        "changed_post",
        "subset",
        "head_link",
        "head_incomplete",
        "no_marker",
        "hidden_marker",
        "extra_control",
        "nested_control",
        "interactive_marker",
        "unparsed_row",
        "duplicate_post",
        "only_survey",
    ],
)
def test_single_page_requires_both_lists(browser, tmp_path, case):
    clock = Clock()
    old = "2026-11-26"
    first, second = row(81, old), row(80, old)
    head_rows = first + second
    landed_rows = {
        "changed_post": first + row(79, old),
        "subset": first,
        "unparsed_row": head_rows + "<tr><td>?</td></tr>",
        "duplicate_post": head_rows + second,
    }.get(case, head_rows)
    if case == "head_incomplete":
        head_rows += first
    if case == "only_survey":
        head_rows = landed_rows = SURVEY
    head_pager = MARKER + (f'<a href="{url(2, None)}">2</a>' if case == "head_link" else "")
    pager = {
        "no_marker": "",
        "hidden_marker": "<em hidden>1</em>",
        "extra_control": MARKER + "<button hidden>다음</button>",
        "interactive_marker": '<em role="button">1</em>',
        "nested_control": "<em>1<button hidden>다음</button></em>",
    }.get(case, MARKER)
    head = date_form(PROFILE, "G", gallery(head_rows, head_pager, empty=False))
    landed = gallery(landed_rows, pager, empty=False)
    visits = []

    def serve(route):
        target = route.request.url
        visits.append(target)
        if target == LOOKUP:
            route.fulfill(json={"result": "success", "data": "-455"})
        else:
            html = {PROFILE.url(): head, LANDING: landed}[target]
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

    result = run(browser, tmp_path, clock, serve)
    assert "next_lookup_date" not in result["progress"] and "부분 확인" in summary_ko(result)
    assert visits == [PROFILE.url(), LOOKUP, LANDING]
    with closing(open_profiles(tmp_path / "store")) as db:
        assert db.execute(
            "SELECT lookup_day FROM period_lookup_days WHERE scope=?", (PROFILE.identity(),)
        ).fetchone() == (PROFILE.end,)
