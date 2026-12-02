"""Drain previously identified date candidates while a multi-page lookup has no position."""

import json
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from urllib.parse import parse_qs

import pytest
from test_configured_search import Clock
from test_date_position import IMAGE, LOOKUP
from test_date_position_days import row, url
from test_date_position_resume import PREFIX, PROFILE
from test_date_position_unlisted import HINT, NEWER, NO_POSITION, OLDER, head
from test_period_empty import gallery
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position

SCOPE = PROFILE.identity()
OTHER = replace(PROFILE, keyword="other").identity()
MULTI = f'<em>1</em><a href="{url(2, None)}">2</a>'
POSITION = "-12000"


def collect(browser, root, clock, panel, serve, *, resume=True):
    with closing(open_profiles(root / "store")) as db, browser.new_context() as ctx:
        ctx.route("**/*", serve)
        return scan_date_position(
            db,
            PROFILE,
            ctx.new_page(),
            root,
            clock.now(),
            panel,
            continue_pages=resume,
            now=clock.now,
        )


def test_held_date_drains_then_resumes_saved_page(browser, tmp_path):
    clock = Clock()
    panel = Panel(clock)
    path = tmp_path / "store"
    with closing(open_profiles(path)) as db, db:
        db.executemany(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain,date_position_candidate)"
            " VALUES(?,?,?,0,?)",
            [
                (SCOPE, "900", clock.now().isoformat(), 0),
                (OTHER, "901", clock.now().isoformat(), 1),
            ],
        )
    png = fixture_assets("held date")["/render-first.png"][1]
    dates, bodies, pages = [], [], []
    hold = False
    stop_on_landing = True

    def serve(route):
        nonlocal stop_on_landing
        target = route.request.url
        if target == PROFILE.url():
            html = head(NEWER + row(902, PROFILE.end) + OLDER, MULTI)
        elif target == LOOKUP:
            dates.append(parse_qs(route.request.post_data)["date"][0])
            route.fulfill(json=NO_POSITION if hold else {"result": "success", "data": POSITION})
            return
        elif target == url(1, POSITION):
            pages.append(1)
            if stop_on_landing:
                panel.stop = True
                stop_on_landing = False
            rows = "".join(row(n, PROFILE.end) for n in range(101, 112))
            html = gallery(rows, f'<em>1</em><a href="{url(2, POSITION)}">2</a>', empty=False)
        elif target == url(2, POSITION):
            pages.append(2)
            html = gallery(
                row(112, PROFILE.end), f'<a href="{url(1, POSITION)}">1</a><em>2</em>', empty=False
            )
        elif target == IMAGE:
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": "inline; filename=held.PNG"},
            )
            return
        else:
            assert target.startswith(PREFIX)
            n = int(target.removeprefix(PREFIX))
            assert 101 <= n <= 112
            bodies.append(n)
            if n == 111 and bodies.count(n) == 1:
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                return
            stamp = "2026.11.26" if n == 102 else "2026.11.28"
            photo = f'<img src="{IMAGE}">' if n in {101, 102, 111} else ""
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamp} 12:00:00">날짜</span>'
                '<span class="title_subject">시험</span></div>'
                f'<div class="write_div">{photo}</div>'
            )
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run():
        return collect(browser, tmp_path, clock, panel, serve)

    def checkpoint():
        with closing(open_profiles(path)) as db:
            return db.execute("SELECT * FROM period_scan_progress").fetchall()

    first = run()
    assert first["status"] == "cancelled" and first["new_candidates"] == 11 and not bodies
    saved_page = checkpoint()
    assert len(saved_page) == 1 and pages == [1]
    panel.stop = False
    hold = True
    bulk = run()
    assert bulk["list_pages"] == bulk["date_lookups"] == bulk["saved_files"] == 1
    assert bulk["detail_pages"] == 10 and bulk["new_candidates"] == 0
    assert (
        bulk["collection"]["initial_pending"] == 11
        and bulk["collection"]["pending_candidates"] == 1
    )
    assert bulk["progress"]["status"] == "date_position_unconfirmed"
    message = summary_ko(bulk)
    assert (
        "조사일을 넘기지 않았습니다" in message
        and "부분 확인" in message
        and "목록 날짜 기준" not in message
    )
    [saved] = tmp_path.rglob("held.PNG")
    mtime = saved.stat().st_mtime_ns
    pause = run()
    assert pause["status"] == "server_wait" and "다음 요청 가능 시각" in summary_ko(pause)
    assert pause["http_status"] == 429
    assert pause["next_request_kst"] == pause["collection"]["next_request_kst"]
    count = len(dates)
    assert run()["status"] == "waiting" and len(dates) == count
    clock.sleep(600)
    last = run()
    assert last["detail_pages"] == last["saved_files"] == 1 and last["target_date"] == PROFILE.end
    assert last["collection"]["pending_candidates"] == 0
    empty = run()
    assert empty["status"] == "date_position_unconfirmed" and "collection" not in empty
    assert checkpoint() == saved_page and pages == [1] and set(dates) == {PROFILE.end}
    with closing(open_profiles(path)) as db:
        assert db.execute("SELECT lookup_day FROM period_lookup_days").fetchone() == (PROFILE.end,)
        assert set(db.execute("SELECT scope,post FROM search_candidates")) == {
            (SCOPE, "900"),
            (OTHER, "901"),
        }
    hold = False
    resumed = run()
    assert resumed["progress"]["resumed"] and pages == [1, 1, 2, 2, 1]
    assert resumed["progress"]["dated_rechecked_pages"] == [2, 1]
    assert "next_lookup_date" not in resumed["progress"]
    assert resumed["new_candidates"] == resumed["detail_pages"] == 1
    assert Counter(bodies) == Counter([*range(101, 113), 111])
    assert len(list(tmp_path.rglob("held.PNG"))) == 2
    assert saved.stat().st_mtime_ns == mtime and saved.read_bytes() == png
    print(
        json.dumps(
            {
                "held_batches": [bulk["detail_pages"], last["detail_pages"]],
                "saved": 2,
                "resumed_pages": pages[1:],
            }
        )
    )


@pytest.mark.parametrize(
    "case", ["deferred", "single", "missing_data", "no_hint", "lookup_limit", "cancel"]
)
def test_held_lookup_preserves_pending_work(browser, tmp_path, case):
    clock = Clock()
    path = tmp_path / "store"
    panel = Panel(clock)
    later = (clock.now() + timedelta(hours=3)).isoformat() if case == "deferred" else ""
    with closing(open_profiles(path)) as db, db:
        db.execute("INSERT INTO period_lookup_days VALUES(?,?)", (SCOPE, PROFILE.start))
        db.execute(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain,date_position_candidate,"
            "retry_after_utc) VALUES(?,?,?,0,1,?)",
            (SCOPE, "81", clock.now().isoformat(), later),
        )
    visits = []

    def serve(route):
        target = route.request.url
        visits.append(target)
        if target == LOOKUP:
            if case == "lookup_limit":
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            else:
                panel.stop = case == "cancel"
                route.fulfill(json={"result": "success"} if case == "missing_data" else NO_POSITION)
        else:
            assert target == PROFILE.url()
            html = head(NEWER + OLDER, MULTI, "" if case == "no_hint" else HINT)
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

    result = collect(browser, tmp_path, clock, panel, serve, resume=case != "single")
    assert (
        visits == [PROFILE.url(), LOOKUP] and result["saved_files"] == result["detail_pages"] == 0
    )
    assert result["status"] == {
        "deferred": "queue_deferred",
        "cancel": "cancelled",
        "lookup_limit": "server_wait",
    }.get(case, "date_position_unconfirmed")
    if case == "deferred":
        assert result["collection"][
            "pending_candidates"
        ] == 1 and "다음 후보 재시도 시각" in summary_ko(result)
    else:
        assert "collection" not in result
    assert result["target_date"] == (PROFILE.end if case == "single" else PROFILE.start)
    with closing(open_profiles(path)) as db:
        assert db.execute("SELECT lookup_day FROM period_lookup_days").fetchone() == (
            PROFILE.start,
        )
        assert db.execute("SELECT post,retry_after_utc FROM search_candidates").fetchone() == (
            "81",
            later,
        )
