"""Resume from a date lookup while keeping the ordinary scan and its queue usable."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from itertools import pairwise
from urllib.parse import parse_qs, urlsplit

import pytest
from test_configured_search import Clock
from test_date_position import IMAGE, LOOKUP, date_form
from test_period_empty import gallery
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.date_position import scan_date_position
from image_monitor.list_links import build_list_url

PROFILE = SearchProfile.parse(
    DEFAULTS | {"mode": "period", "start": "2026-11-27", "end": "2026-11-28"}
)
PREFIX = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
STAMP = "2026.11.28 12:30:00"


@pytest.mark.parametrize(
    "case",
    [
        "resume",
        "changed_rows",
        "changed_link",
        "moved_date",
        "stop",
        "retry_after",
        "jump",
        "shared_cursor",
    ],
)
def test_resume_from_end_date(tmp_path, browser, case):
    clock = Clock()
    path = tmp_path / "db"
    scope = PROFILE.identity()
    sequential = (scope, 8, "-700", '{"scoped_boundary":["98"],"next_url":null}', "[]")
    with closing(open_profiles(path)) as db, db:
        db.execute("INSERT INTO period_scan_progress VALUES(?,?,?,?,?)", sequential)
        db.execute(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,1)",
            (scope, "90", clock.now().isoformat()),
        )
        db.execute(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain,retry_after_utc)"
            " VALUES(?,?,?,1,?)",
            (scope, "99", clock.now().isoformat(), (clock.now() + timedelta(hours=3)).isoformat()),
        )
    position = "-12000"
    contents = {
        1: ["99", "100", "101", "102", "103", "104", "105"],
        2: ["105", "106", "107", "108", "109", "110", "80"],
        3: ["111", "112", "113", "114"],
        4: ["114", "115"],
        5: ["116"],
    }
    dates = {"80": "2026.11.26 23:59:59"}
    png = fixture_assets("date resume")["/render-first.png"][1]
    query_dates = []
    stages = []
    times = []
    run_number = 0
    panel = None

    def url(page, cursor):
        return build_list_url(
            PROFILE.kind, PROFILE.gallery, PROFILE.keyword, page, cursor, search_type=PROFILE.search
        )

    def serve(route):
        target = route.request.url
        if target == IMAGE:
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": "inline; filename=dated.PNG"},
            )
            return
        times.append(clock.now())
        if target == PROFILE.url():
            stages.append("head")
            html = date_form(PROFILE, "G")
        elif target == LOOKUP:
            stages.append("lookup")
            query_dates.append(parse_qs(route.request.post_data)["date"][0])
            route.fulfill(json={"result": "success", "data": position})
            return
        elif target.startswith(PREFIX):
            n = target.removeprefix(PREFIX)
            stages.append("post-" + n)
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{STAMP}">날짜</span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div"><img src="{IMAGE}"></div>'
            )
        else:
            query = parse_qs(urlsplit(target).query)
            n = int(query["page"][0])
            assert target == url(n, position) and n in contents
            stages.append(n)
            if case == "retry_after" and run_number == 1 and n == 2:
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                return
            ids = contents[n]
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{post}</td><td class="gall_tit">'
                f'<a href="{PREFIX}{post}">사진</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{dates.get(post, STAMP)}">날짜</td></tr>'
                for post in ids
            )
            next_number = n + 1
            if case == "jump" or (case == "changed_link" and n == 3 and run_number == 2):
                next_number += 1
            links = f"<em>{n}</em>"
            if n < 5:
                links += f'<a href="{url(next_number, position)}">{next_number}</a>'
            links += f'<a class="search_next" href="{url(1, "-999")}">다음 검색</a>'
            html = gallery(rows, links, empty=False)
            if case == "stop" and run_number == 1 and n == 1:
                panel.stop = True
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run(profile=PROFILE):
        nonlocal run_number, panel
        run_number += 1
        stages.clear()
        panel = Panel(clock)
        with closing(open_profiles(path)) as db:
            ctx = browser.new_context()
            try:
                ctx.route("**/*", serve)
                r = scan_date_position(
                    db,
                    profile,
                    ctx.new_page(),
                    tmp_path,
                    clock.now(),
                    panel,
                    continue_pages=True,
                    now=clock.now,
                )
            finally:
                ctx.close()
            assert (
                db.execute("SELECT * FROM period_scan_progress WHERE scope=?", (scope,)).fetchone()
                == sequential
            )
            assert db.execute(
                "SELECT date_position_candidate FROM search_candidates WHERE scope=? AND post='90'",
                (scope,),
            ).fetchone() == (0,)
        assert "부분 확인" in summary_ko(r)
        return r

    def pages():
        return [stage for stage in stages if isinstance(stage, int)]

    first = run()
    assert stages[:2] == ["head", "lookup"]
    if case in {"stop", "retry_after"}:
        assert first["status"] == ("cancelled" if case == "stop" else "server_wait")
        assert first["progress"]["confirmed_pages"] == [1] and first["saved_files"] == 0
        if case == "retry_after":
            assert run()["status"] == "waiting" and not stages
            clock.sleep(600)
        first = run()
        assert first["progress"]["resumed"]
    if case == "jump":
        assert pages() == [1] and first["progress"]["status"] == "period_unconfirmed"
        assert first["saved_files"] == 6
        print(json.dumps({"case": case, "pages": pages(), "saved": 6}))
        return
    assert pages() == [1, 2, 3] and first["progress"]["status"] == "period_page_limit"
    assert first["saved_files"] == 10 and first["before_start"] == 1
    assert first["collection"]["pending_candidates"] == 6
    saved = {f: f.stat().st_mtime_ns for f in tmp_path.rglob("dated.PNG")}
    assert len(saved) == 10 and all(f.read_bytes() == png for f in saved)
    if case == "changed_rows":
        contents[3] = ["117", "113", "114"]
    if case == "moved_date":
        position = "-13000"
    if case == "shared_cursor":
        other = replace(PROFILE, end="2026-11-27")
        separate = run(other)
        assert query_dates[-1] == other.end and pages() == [1, 2, 3]
        assert not separate["progress"].get("resumed") and separate["saved_files"] == 0
    second = run()
    if case in {"changed_rows", "changed_link"}:
        assert pages() == [3] and second["progress"]["status"] == "period_restart"
        assert "경계가 달라져" in summary_ko(second)
        assert second["saved_files"] == (6 if case == "changed_rows" else 5)
        assert run()["progress"]["status"] == "period_page_limit" and pages() == [1, 2, 3]
        second = run()
    elif case == "moved_date":
        assert pages() == [1, 2, 3] and second["progress"]["date_position_changed"]
        assert "새 위치" in summary_ko(second)
        second = run()
    assert pages() == [3, 4, 5] and second["progress"]["resumed"]
    assert second["progress"]["status"] == "period_unconfirmed"
    assert second["collection"]["pending_candidates"] == 1
    clock.sleep(3 * 3600)
    final = run()
    assert pages() == [1, 2, 3] and final["saved_files"] == 1 and "post-99" in stages
    assert final["collection"]["pending_candidates"] == 0
    assert all(f.stat().st_mtime_ns == stamp for f, stamp in saved.items())
    files = list(tmp_path.rglob("dated.PNG"))
    assert len(files) == (19 if case == "changed_rows" else 18) and all(
        f.read_bytes() == png for f in files
    )
    assert all((b - a).total_seconds() >= 60 for a, b in pairwise(times))
    print(
        json.dumps(
            {
                "case": case,
                "resumed_pages": [3, 4, 5],
                "files": len(files),
                "route_pending": 0,
                "other_pending": 1,
                "original_files_preserved": True,
            }
        )
    )
