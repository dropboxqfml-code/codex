"""Reopen a fixed-period lookup after a verified empty search window."""

import json
from contextlib import closing
from dataclasses import replace
from urllib.parse import parse_qs

import pytest
from test_configured_search import Clock
from test_date_position import IMAGE, LOOKUP, date_form
from test_date_position_resume import PROFILE
from test_period_empty import SURVEY, gallery, next_search
from test_period_recheck import previous
from test_period_subject_rows import AD
from test_period_subject_rows import SURVEY as SUBJECT_SURVEY
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position
from image_monitor.list_links import LIST_PATHS, build_list_url


@pytest.mark.parametrize(
    ("kind", "case"),
    [("normal", "next"), ("minor", "pair"), ("mini", "previous"), ("minor", "shared")],
)
def test_empty_date_walk(browser, tmp_path, kind, case):
    clock = Clock()
    profile = replace(PROFILE, kind=kind, gallery="fixture")
    scope = profile.identity()
    path = tmp_path / "store"
    head = profile.url()
    kind_code = {"normal": "G", "minor": "M", "mini": "MI"}[kind]
    post = (
        "https://gall.dcinside.com"
        + LIST_PATHS[kind].replace("/lists/", "/view/")
        + "?id=fixture&no=81"
    )
    png = fixture_assets("empty day")["/render-first.png"][1]
    checkpoint = (scope, 3, "-4000", '{"scoped_boundary":["82"],"next_url":null}', "[]")
    with closing(open_profiles(path)) as db, db:
        db.execute("INSERT INTO period_scan_progress VALUES(?,?,?,?,?)", checkpoint)
        db.executemany(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain,date_position_candidate)"
            " VALUES(?,?,?,1,?)",
            [
                (scope, post_id, clock.now().isoformat(), tagged)
                for post_id, tagged in [("81", 1), ("82", 0)]
            ],
        )

    def url(pos):
        return build_list_url(
            kind, profile.gallery, profile.keyword, search_pos=pos, search_type=profile.search
        )

    positions = {profile.end: "-10001", profile.start: "-10001" if case == "shared" else "-8801"}
    controls = {"previous": previous(url("-20001")), "next": next_search(url("-1"))}
    pager = controls.get(case, controls["previous"] + controls["next"])
    rows = SURVEY if kind == "normal" else SUBJECT_SURVEY + AD
    dates, listings, inspected = [], [], []
    wait_once = case == "pair"
    stop_once = case == "previous"

    def run(*, single=False):
        nonlocal stop_once, wait_once
        panel = Panel(clock)

        def serve(route):
            nonlocal stop_once, wait_once
            target = route.request.url
            if target == head:
                html = date_form(profile, kind_code)
            elif target == LOOKUP:
                day = parse_qs(route.request.post_data)["date"][0]
                dates.append(day)
                route.fulfill(json={"result": "success", "data": positions[day]})
                return
            elif target in {url(pos) for pos in positions.values()}:
                listings.append(target)
                if wait_once and dates[-1] == profile.start:
                    wait_once = False
                    route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                    return
                if stop_once:
                    stop_once = False
                    panel.stop = True
                html = gallery(rows, pager)
            elif target == post:
                inspected.append(target)
                html = (
                    '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                    '<span class="gall_date" title="2026.11.27 14:00:00">날짜</span>'
                    '<span class="title_subject">사진</span></div>'
                    f'<div class="write_div"><img src="{IMAGE}"></div>'
                )
            elif target == IMAGE:
                route.fulfill(
                    content_type="image/png",
                    body=png,
                    headers={"Content-Disposition": "inline; filename=empty-day.PNG"},
                )
                return
            else:
                pytest.fail(f"unexpected request {target}")
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

        with closing(open_profiles(path)) as db:
            ctx = browser.new_context()
            try:
                ctx.route("**/*", serve)
                result = scan_date_position(
                    db,
                    profile,
                    ctx.new_page(),
                    tmp_path,
                    clock.now(),
                    panel,
                    continue_pages=not single,
                    now=clock.now,
                )
            finally:
                ctx.close()
            assert (
                db.execute("SELECT * FROM period_scan_progress WHERE scope=?", (scope,)).fetchone()
                == checkpoint
            )
            assert db.execute(
                "SELECT date_position_candidate FROM search_candidates WHERE scope=? AND post='82'",
                (scope,),
            ).fetchone() == (0,)
        return result

    end = run()
    assert dates == [profile.end] and listings == [url(positions[profile.end])]
    assert end["progress"]["date_window_end"] == "empty"
    assert end["progress"]["next_lookup_date"] == profile.start
    assert "조회한 검색 구간에 일반 글이 없습니다" in summary_ko(end)
    assert "부분 확인" in summary_ko(end)
    if case == "previous":
        assert end["status"] == "cancelled" and not inspected
    else:
        assert end["saved_files"] == 1 and inspected == [post]
    if case == "shared":
        assert run(single=True)["target_date"] == profile.end
    if case == "pair":
        assert run()["status"] == "server_wait" and dates[-1] == profile.start
        count = len(listings)
        assert run()["status"] == "waiting" and len(listings) == count
        clock.sleep(600)
    start = run()
    assert start["target_date"] == profile.start and start["progress"]["date_round_finished"]
    assert start["progress"]["date_window_end"] == "empty" and "시작일" in summary_ko(start)
    assert start["progress"]["new_candidates"] == 0 and inspected == [post]
    [file] = tmp_path.rglob("empty-day.PNG")
    modified = file.stat().st_mtime_ns
    assert run()["target_date"] == profile.end and inspected == [post]
    assert file.read_bytes() == png and file.stat().st_mtime_ns == modified
    print(json.dumps({"kind": kind, "case": case, "dates": dates, "saved": len(inspected)}))


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate_next",
        "duplicate_previous",
        "same_window",
        "no_position",
        "page_two",
        "foreign",
        "hidden",
        "unexpected_row",
        "extra_control",
        "wrong_label",
    ],
)
def test_unconfirmed_empty_date_holds(browser, tmp_path, case):
    clock = Clock()
    pos = "-10001"
    head = PROFILE.url()

    def url(position):
        return build_list_url(
            PROFILE.kind,
            PROFILE.gallery,
            PROFILE.keyword,
            search_pos=position,
            search_type=PROFILE.search,
        )

    ahead = next_search(url("-1"))
    back = previous(url("-20001"))
    pager = {
        "missing": "",
        "duplicate_next": ahead + next_search(url("-2")),
        "duplicate_previous": back + previous(url("-20002")),
        "same_window": next_search(url(pos)),
        "no_position": next_search(head),
        "page_two": next_search(url("-1").replace("page=1", "page=2")),
        "foreign": next_search(url("-1").replace(PROFILE.gallery, "other")),
        "hidden": '<a hidden class="search_next" href="/x">다음 검색</a>' + back,
        "extra_control": back + "<button>목록</button>",
        "wrong_label": ahead.replace("다음 검색", "이전 검색"),
    }.get(case, ahead)
    rows = SURVEY + ("<tr><td>?</td></tr>" if case == "unexpected_row" else "")
    visits = []

    def serve(route):
        target = route.request.url
        visits.append(target)
        if target == LOOKUP:
            route.fulfill(json={"result": "success", "data": pos})
        else:
            assert target in (head, url(pos))
            html = date_form(PROFILE, "G") if target == head else gallery(rows, pager)
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

    with closing(open_profiles(tmp_path / "store")) as db:
        ctx = browser.new_context()
        try:
            ctx.route("**/*", serve)
            result = scan_date_position(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                Panel(clock),
                continue_pages=True,
                now=clock.now,
            )
        finally:
            ctx.close()
        assert db.execute(
            "SELECT lookup_day FROM period_lookup_days WHERE scope=?", (PROFILE.identity(),)
        ).fetchone() == (PROFILE.end,)
    assert visits == [head, LOOKUP, url(pos)] and not result["saved_files"]
    assert "next_lookup_date" not in result["progress"]
    assert "부분 확인" in summary_ko(result)
