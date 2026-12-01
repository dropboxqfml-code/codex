"""Corroborate the gallery's successful null position before continuing to another date."""

import json
from contextlib import closing
from urllib.parse import parse_qs

import pytest
from test_configured_search import Clock
from test_date_position import IMAGE, LOOKUP, date_form
from test_date_position_days import row, url
from test_date_position_resume import PREFIX, PROFILE
from test_date_position_single import MARKER, run
from test_period_empty import SURVEY, gallery
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import open_profiles, summary_ko

HINT = (
    '<div class="pop_content schmove"><div class="inner fast"><div class="hint_txt font_red">'
    "! 검색 결과가 없습니다. 게시물 작성일을 다시 선택해 주세요.</div></div></div>"
)
OLDER = row(80, "2026-11-26")
NEWER = row(90, "2026-11-29")
NO_POSITION = {"result": "success", "data": None}


def head(rows, marker=MARKER, hint=HINT):
    html = date_form(PROFILE, "G", gallery(rows, marker, empty=False))
    return html.replace('<input id="calendarInput"', hint + '<input id="calendarInput"')


def test_unlisted_day_resume_with_pending_body(browser, tmp_path):
    clock = Clock()
    days, bodies = [], []
    png = fixture_assets("unlisted date")["/render-first.png"][1]
    path = tmp_path / "store"
    with closing(open_profiles(path)) as db, db:
        db.executemany(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain,date_position_candidate)"
            " VALUES(?,?,?,1,?)",
            [
                (PROFILE.identity(), n, clock.now().isoformat(), tag)
                for n, tag in [("81", 1), ("82", 0)]
            ],
        )

    def serve(route):
        target = route.request.url
        if target == LOOKUP:
            day = parse_qs(route.request.post_data)["date"][0]
            days.append(day)
            if day == PROFILE.start and days.count(day) == 1:
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            else:
                route.fulfill(json=NO_POSITION)
        elif target == PROFILE.url():
            route.fulfill(
                content_type="text/html; charset=utf-8", body=head(OLDER + SURVEY + NEWER)
            )
        elif target == IMAGE:
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": "inline; filename=unlisted.PNG"},
            )
        else:
            assert target == PREFIX + "81"
            bodies.append(target)
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.27 12:00:00">날짜</span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div"><img src="{IMAGE}"></div>'
            )
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

    assert (
        run(browser, tmp_path, clock, serve, continue_pages=False)["status"]
        == "date_position_unconfirmed"
    )
    end = run(browser, tmp_path, clock, serve)
    assert end["progress"]["date_window_end"] == "unlisted_day"
    assert end["progress"]["next_lookup_date"] == PROFILE.start
    assert end["list_pages"] == end["saved_files"] == 1 and end["new_candidates"] == 0
    message = summary_ko(end)
    assert (
        "조사일이 없습니다" in message
        and "부분 확인" in message
        and "목록 날짜 기준" not in message
    )
    [saved] = tmp_path.rglob("unlisted.PNG")
    mtime = saved.stat().st_mtime_ns
    assert run(browser, tmp_path, clock, serve)["status"] == "server_wait"
    assert run(browser, tmp_path, clock, serve)["status"] == "waiting"
    clock.sleep(600)
    earlier = run(browser, tmp_path, clock, serve)
    assert earlier["target_date"] == PROFILE.start and earlier["progress"]["date_round_finished"]
    assert earlier["progress"]["next_lookup_date"] == PROFILE.end
    assert run(browser, tmp_path, clock, serve)["target_date"] == PROFILE.end
    assert days == [PROFILE.end, PROFILE.end, PROFILE.start, PROFILE.start, PROFILE.end]
    assert (
        bodies == [PREFIX + "81"]
        and saved.read_bytes() == png
        and saved.stat().st_mtime_ns == mtime
    )
    with closing(open_profiles(path)) as db:
        assert db.execute("SELECT post FROM search_candidates").fetchall() == [("82",)]
    print(json.dumps({"lookup_dates": days, "saved": 1, "remaining": 1}))


@pytest.mark.parametrize(
    "case",
    [
        "same_day",
        "unreadable_date",
        "unparsed_row",
        "only_older",
        "only_newer",
        "second_page",
        "missing_hint",
        "wrong_hint",
        "foreign_hint",
        "missing_data",
        "empty_string",
        "failed",
        "extra_field",
        "saved_page",
        "saved_prior_page",
        "concurrent_advance",
    ],
)
def test_unconfirmed_position_keeps_date(browser, tmp_path, case):
    clock = Clock()
    path = tmp_path / "store"
    scope = PROFILE.identity()
    day = PROFILE.start if case == "saved_prior_page" else PROFILE.end
    checkpoint = None
    if case in {"saved_page", "saved_prior_page"}:
        parts = ["date_position", scope] + ([day] if day != PROFILE.end else [])
        checkpoint = (json.dumps(parts), 2, "-455", '{"scoped_boundary":["80"]}', "[]")
        with closing(open_profiles(path)) as db, db:
            db.execute("INSERT INTO period_lookup_days VALUES(?,?)", (scope, day))
            db.execute("INSERT INTO period_scan_progress VALUES(?,?,?,?,?)", checkpoint)
    rows = {
        "same_day": NEWER + row(81, day) + OLDER,
        "unreadable_date": NEWER + row(81, "2026-13-40") + OLDER,
        "unparsed_row": NEWER + "<tr><td>?</td></tr>" + OLDER,
        "only_older": OLDER,
        "only_newer": NEWER,
    }.get(case, NEWER + OLDER)
    marker = MARKER + (f'<a href="{url(2, None)}">2</a>' if case == "second_page" else "")
    hint = {
        "missing_hint": "",
        "wrong_hint": HINT.replace("검색 결과", "응답"),
        "foreign_hint": "",
    }.get(case, HINT)
    html = head(rows, marker, hint) + (HINT if case == "foreign_hint" else "")
    reply = {
        "missing_data": {"result": "success"},
        "failed": {"result": "fail", "data": None},
        "empty_string": {"result": "success", "data": ""},
        "extra_field": NO_POSITION | {"error": True},
    }.get(case, NO_POSITION)
    requests = []

    def serve(route):
        requests.append(route.request.url)
        if route.request.url == LOOKUP:
            if case == "concurrent_advance":
                with closing(open_profiles(path)) as db, db:
                    db.execute(
                        "UPDATE period_lookup_days SET lookup_day=? WHERE scope=?",
                        (PROFILE.start, scope),
                    )
            route.fulfill(json=reply)
        else:
            assert route.request.url == PROFILE.url()
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

    result = run(browser, tmp_path, clock, serve)
    assert requests == [PROFILE.url(), LOOKUP]
    assert result["status"] == "date_position_unconfirmed" and "progress" not in result
    assert result["saved_files"] == 0 and "부분 확인" in summary_ko(result)
    with closing(open_profiles(path)) as db:
        assert db.execute("SELECT lookup_day FROM period_lookup_days").fetchone() == (
            PROFILE.start if case == "concurrent_advance" else day,
        )
        assert db.execute("SELECT * FROM period_scan_progress").fetchone() == checkpoint
