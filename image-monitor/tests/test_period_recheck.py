"""Follow both directions of an empty gallery window, then keep collecting queued posts."""

import json
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from test_configured_search import Clock
from test_period_empty import FIRST, ORDINARY, PROFILE, SURVEY, gallery, next_search
from test_search_backlog import Panel
from test_search_list import open_test_browser
from test_since_history import POST, STAMPS

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.period_scan import period_recheck_kst, scan_period
from image_monitor.search_monitor import monitor

MIDDLE = FIRST + "&search_pos=-10001"
LAST = FIRST + "&search_pos=-1"


def previous(url):
    return f'<a class="search_prev" href="{url}">이전 검색</a>'


def head(posts):
    rows = "".join(
        ORDINARY.replace("81", post).replace("2026.11.27 00:00:00", STAMPS[post]) for post in posts
    )
    return gallery(rows, "<em>1</em>" + next_search(MIDDLE), empty=False)


def detail(post):
    return (
        '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
        f'<span class="gall_date" title="{STAMPS[post]}">날짜</span>'
        '<span class="title_subject">사진</span></div><div class="write_div">본문</div>'
    )


@pytest.mark.parametrize("mode", ["period", "since"])
def test_reciprocal_empty_window(tmp_path, mode):
    clock = Clock()
    path = tmp_path / "db"
    profile = (
        PROFILE
        if mode == "period"
        else SearchProfile.parse(DEFAULTS | {"mode": "since", "start": PROFILE.start})
    )
    pages = {
        FIRST: head(["100"]),
        MIDDLE: gallery(SURVEY, previous(FIRST) + next_search(LAST)),
        LAST: gallery(SURVEY, previous(MIDDLE)),
    }
    visits = []

    def serve(route):
        url = route.request.url
        if url in pages:
            visits.append({FIRST: "head", MIDDLE: "middle", LAST: "last"}[url])
            html = pages[url]
        else:
            assert url.startswith(POST)
            post = url.removeprefix(POST)
            visits.append(post)
            html = detail(post)
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run():
        visits.clear()
        with closing(open_profiles(path)) as db, open_test_browser() as browser:
            ctx = browser.new_context()
            ctx.route("**/*", serve)
            args = (db, profile, ctx.new_page(), tmp_path, clock.now(), Panel(clock))
            if mode == "period":
                return scan_period(*args, now=clock.now)
            return monitor(*args, cycle_limit=1, now=clock.now)

    if mode == "since":
        assert run()["last_history_turn"]["status"] == "period_page_limit"
        assert visits == ["head", "100", "middle"]
    observed = run()
    scan = observed if mode == "period" else observed["last_history_turn"]
    assert scan["status"] == "period_unconfirmed"
    assert visits == ["head", "middle", "last"]
    due = datetime.fromisoformat(scan["history_recheck_kst"])
    assert due == clock.now() + timedelta(hours=1)
    with closing(open_profiles(path)) as db, db:
        queued = ["81", "82", "76"] if mode == "period" else ["81", "82"]
        for post in queued:
            db.execute(
                "INSERT INTO search_candidates"
                "(scope,post,first_seen,uncertain,attempts,retry_after_utc)"
                " VALUES(?,?,?,?,?,?)",
                (
                    profile.identity(),
                    post,
                    clock.now().isoformat(),
                    1,
                    1,
                    (clock.now() + timedelta(minutes=10)).isoformat(),
                ),
            )
        other = SearchProfile.parse(DEFAULTS | {"keyword": "other"})
        assert period_recheck_kst(db, other.identity(), clock.now()) is None
        db.execute(
            "INSERT INTO search_unresolved_windows VALUES(?,?,?,?,?)",
            (profile.identity(), clock.now().isoformat(), '["100"]', '["81"]', "no_overlap"),
        )
    waiting = run()
    assert waiting["history_recheck_kst"] == due.isoformat()
    assert waiting["pending_candidates"] == len(queued)
    assert visits == ([] if mode == "period" else ["head"])
    if mode == "period":
        assert waiting["collection"]["status"] == "queue_deferred"
        assert waiting["remaining_gaps"] == 1 and "미확인 구간 1개" in summary_ko(waiting)
    else:
        assert "history_turn_reserved" not in waiting["last_cycle"]
    assert "부분 확인" in summary_ko(waiting) and due.isoformat() in summary_ko(waiting)
    clock.sleep(600)
    if mode == "since":
        pages[FIRST] = head(["101", "100"])
    collected = run()
    assert collected["pending_candidates"] == 0 and collected["detail_pages"] == 3
    assert sorted(visits) == sorted(queued + (["head", "101"] if mode == "since" else []))
    clock.value = due - timedelta(seconds=1)
    assert run()["history_recheck_kst"] == due.isoformat()
    assert visits == ([] if mode == "period" else ["head"])
    clock.value = due
    # The route changed upstream during the pause. Traverse from the head and pick up 70.
    pages[MIDDLE] = gallery(ORDINARY.replace("81", "70"), "<em>1</em>", empty=False)
    reopened = run()
    resumed = reopened if mode == "period" else reopened["last_history_turn"]
    assert resumed["rechecking_from_head"] and "history_recheck_kst" not in resumed
    assert visits[:2] == ["head", "middle"] and "last" not in visits
    if mode == "since":
        assert reopened["pending_candidates"] == 1
        assert run()["pending_candidates"] == 0 and "70" in visits
    else:
        assert reopened["pending_candidates"] == 0 and visits[-1] == "70"
    print(json.dumps({"mode": mode, "due": due.isoformat(), "posts_checked": 3, "new_post": "70"}))


@pytest.mark.parametrize(
    "case", ["wrong_window", "foreign_query", "duplicate", "hidden", "wrong_label", "open_period"]
)
def test_route_recheck_eligibility(tmp_path, case):
    clock = Clock()
    return_links = {
        "open_period": previous(MIDDLE),
        "wrong_window": previous(FIRST),
        "foreign_query": previous(MIDDLE.replace("s_keyword=ai", "s_keyword=other")),
        "duplicate": previous(MIDDLE) * 2,
        "hidden": previous(MIDDLE).replace("<a ", "<a hidden "),
        "wrong_label": previous(MIDDLE).replace("이전 검색", "다음 검색"),
    }
    pages = {
        FIRST: gallery(SURVEY, next_search(MIDDLE)),
        MIDDLE: gallery(SURVEY, next_search(LAST)),
        LAST: gallery(SURVEY, return_links[case]),
    }
    with closing(open_profiles(tmp_path / "db")) as db, open_test_browser() as browser:
        ctx = browser.new_context()
        ctx.route(
            "**/*",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8", body=pages[route.request.url]
            ),
        )
        profile = (
            SearchProfile.parse(
                DEFAULTS | {"mode": "period", "start": PROFILE.start, "end": "2026-11-29"}
            )
            if case == "open_period"
            else PROFILE
        )
        result = scan_period(
            db, profile, ctx.new_page(), tmp_path, clock.now(), Panel(clock), now=clock.now
        )
        assert result["status"] == "period_unconfirmed" and result["list_pages"] == 3
        assert "history_recheck_kst" not in result
        if case == "open_period":
            assert result["open_period_recheck"] and "지정 기간이 끝나기 전" in summary_ko(result)
            pages[FIRST] = gallery(ORDINARY, "<em>1</em>", empty=False)
            pages[POST + "81"] = detail("81")
            reopened = scan_period(
                db, profile, ctx.new_page(), tmp_path, clock.now(), Panel(clock), now=clock.now
            )
            assert (
                reopened["rechecking_from_head"]
                and reopened["new_candidates"] == reopened["detail_pages"] == 1
            )
        else:
            assert db.execute("SELECT search_pos FROM period_scan_progress").fetchone() == (
                "-10001",
            )
