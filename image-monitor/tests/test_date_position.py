"""Exercise the end-date lookup and one-page collection through Chromium."""

import json
from contextlib import closing
from datetime import timedelta
from html import escape
from itertools import pairwise
from urllib.parse import parse_qs

import pytest
from test_configured_search import Clock
from test_period_empty import SURVEY, gallery
from test_period_subject_rows import AD
from test_period_subject_rows import SURVEY as SUBJECT_SURVEY
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.date_position import scan_date_position
from image_monitor.list_links import LIST_PATHS, build_list_url

LOOKUP = "https://gall.dcinside.com/ajax/search_ajax/search_date/"
IMAGE = "https://images.example/date.png"


def date_form(profile, kind_code, markup=None):
    if markup is None:
        markup = gallery(SURVEY, "<em>1</em>")
    controls = (
        '<div class="bottom_movebox"><button class="btn_schmove">빠른 이동</button></div>'
        '<div class="fast_move_lyr" hidden><input id="calendarInput" readonly>'
        '<button class="fast_move_btn">확인</button></div>'
    )
    return markup.replace("</div></div><section>", "</div>" + controls + "</div><section>") + (
        f'<input type="hidden" id="gallery_id" value="{profile.gallery}">'
        f'<input type="hidden" id="s_type" value="{profile.search}">'
        f'<input type="hidden" id="s_keyword" value="{escape(profile.keyword)}">'
        f"<script>window._GALLERY_TYPE_='{kind_code}';"
        "window.get_cookie=name=>name==='ci_c'?'fixture-only':'';</script>"
    )


@pytest.mark.parametrize(
    ("kind", "case"),
    [
        ("normal", "collect"),
        ("minor", "collect"),
        ("mini", "collect"),
        ("minor", "deferred"),
        ("normal", "missing_form"),
        ("mini", "wrong_keyword"),
        ("normal", "no_position"),
        ("normal", "invalid_position"),
        ("normal", "retry_after"),
        ("normal", "empty_page"),
        ("minor", "ambiguous_row"),
        ("normal", "future"),
        ("normal", "changed_document"),
        ("normal", "cancel"),
    ],
)
def test_end_date_lookup(tmp_path, browser, kind, case):
    clock = Clock()
    profile = SearchProfile.parse(
        DEFAULTS
        | {
            "kind": kind,
            "gallery": "fixture",
            "search": "search_subject",
            "keyword": "커피 & 차",
            "mode": "period",
            "start": "2026-11-27",
            "end": "2026-12-01" if case == "future" else "2026-11-28",
        }
    )
    kind_code = {"normal": "G", "minor": "M", "mini": "MI"}[kind]
    head = profile.url()
    landing = build_list_url(
        kind, profile.gallery, profile.keyword, search_pos="-10001", search_type=profile.search
    )
    other = landing.replace("id=fixture", "id=other")
    prefix = (
        "https://gall.dcinside.com" + LIST_PATHS[kind].replace("lists", "view") + "?id=fixture&no="
    )
    stamps = {
        "81": "2026.11.26 23:59:59",
        "82": "2026.11.27 00:00:00",
        "83": "2026.11.29 00:00:00",
        "84": "2026.11.28 23:59:59",
        "85": "10:55",
    }
    rows = "".join(
        f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
        f'<a href="{prefix}{n}">사진</a></td><td class="gall_writer">닉</td>'
        f'<td class="gall_date" title="{stamp}">날짜</td></tr>'
        for n, stamp in stamps.items()
    )
    if kind != "normal":
        specials = SUBJECT_SURVEY + AD
        if case == "ambiguous_row":
            specials = specials.replace("icon_n_survey", "icon_pic")
        rows = specials.replace("ub-content empty_list", "ub-content") + rows
    visits = []
    times = []
    forms = []
    png = fixture_assets("date page")["/render-first.png"][1]
    scope = profile.identity()
    path = tmp_path / "db"
    checkpoint = (scope, 2, None, '{"scoped_boundary":["91"],"next_url":null}', "[]")
    with closing(open_profiles(path)) as db, db:
        db.execute("INSERT INTO period_scan_progress VALUES(?,?,?,?,?)", checkpoint)
        db.execute(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,?)",
            (scope, "90", clock.now().isoformat(), 1),
        )
        if case == "deferred":
            db.execute(
                "INSERT INTO search_candidates(scope,post,first_seen,uncertain,retry_after_utc)"
                " VALUES(?,?,?,?,?)",
                (
                    scope,
                    "84",
                    clock.now().isoformat(),
                    1,
                    (clock.now() + timedelta(hours=1)).isoformat(),
                ),
            )

    def serve(route):
        url = route.request.url
        if url == IMAGE:
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": "inline; filename=date.PNG"},
            )
            return
        times.append(clock.now())
        if url == head:
            visits.append("head")
            html = date_form(profile, kind_code)
            if case == "missing_form":
                html = html.replace('class="fast_move_lyr"', 'class="other-widget"')
            if case == "wrong_keyword":
                html = html.replace('id="s_keyword"', 'id="unrelated_keyword"')
        elif url == LOOKUP:
            visits.append("lookup")
            forms.append(parse_qs(route.request.post_data))
            assert route.request.method == "POST"
            if case == "retry_after":
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            else:
                position = {"no_position": "", "invalid_position": "https://example.com"}.get(
                    case, -10001
                )
                route.fulfill(json={"result": "success", "data": position})
            return
        elif url == landing:
            visits.append("landing")
            html = (
                gallery(SURVEY, "<em>1</em>")
                if case == "empty_page"
                else gallery(rows, "<em>1</em>", empty=False)
            )
            if case == "changed_document":
                html += f"<script>history.replaceState(null,'',{json.dumps(other)})</script>"
        elif url.startswith(prefix):
            n = url.removeprefix(prefix)
            visits.append(n)
            stamp = stamps["83"] if n == "85" else stamps[n]
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamp}">날짜</span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div"><img src="{IMAGE}"></div>'
            )
        else:
            visits.append("unexpected")
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run():
        panel = Panel(clock)
        if case == "cancel":
            panel.stopped = lambda: bool(visits)
        with closing(open_profiles(path)) as db:
            ctx = browser.new_context()
            try:
                ctx.route("**/*", serve)
                result = scan_date_position(
                    db, profile, ctx.new_page(), tmp_path, clock.now(), panel, now=clock.now
                )
            finally:
                ctx.close()
            assert db.execute("SELECT * FROM period_scan_progress").fetchone() == checkpoint
            assert db.execute(
                "SELECT 1 FROM search_candidates WHERE scope=? AND post='90'", (scope,)
            ).fetchone()
            return result

    result = run()
    assert "부분 확인" in summary_ko(result)
    assert "fixture-only" not in json.dumps(result)
    if forms:
        assert forms == [
            {
                "ci_t": ["fixture-only"],
                "date": [profile.end],
                "id": [profile.gallery],
                "keyword": [profile.keyword],
                "s_type": [profile.search],
                "_GALLTYPE_": [kind_code],
            }
        ]
    if case in {"collect", "deferred"}:
        assert visits[:3] == ["head", "lookup", "landing"]
        assert (
            result["before_start"],
            result["in_range"],
            result["outside"],
            result["unknown"],
        ) == (1, 2, 2, 1)
        assert result["search_pos"] == "-10001"
        assert set(visits[3:]) == ({"82", "85"} if case == "deferred" else {"82", "84", "85"})
        assert result["saved_files"] == (1 if case == "deferred" else 2)
        assert "종료일 이후 1건" in summary_ko(result)
        assert all((b - a).total_seconds() >= 60 for a, b in pairwise(times))
        files = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("date.PNG")}
        assert len(files) == result["saved_files"] and all(p.read_bytes() == png for p in files)
        visits.clear()
        again = run()
        assert again["saved_files"] == again["new_candidates"] == 0 and visits == [
            "head",
            "lookup",
            "landing",
        ]
        assert again["status"] == ("queue_deferred" if case == "deferred" else "queue_empty")
        assert all(p.stat().st_mtime_ns == stamp for p, stamp in files.items())
    else:
        status, expected = {
            "missing_form": ("date_form_unavailable", ["head"]),
            "wrong_keyword": ("date_form_unavailable", ["head"]),
            "cancel": ("cancelled", ["head"]),
            "no_position": ("date_position_unconfirmed", ["head", "lookup"]),
            "invalid_position": ("date_position_unconfirmed", ["head", "lookup"]),
            "retry_after": ("server_wait", ["head", "lookup"]),
            "empty_page": ("queue_empty", ["head", "lookup", "landing"]),
            "ambiguous_row": ("partial_page", ["head", "lookup", "landing"]),
            "future": ("date_position_future", []),
            "changed_document": ("inspection_failed", ["head", "lookup", "landing"]),
        }[case]
        assert result["status"] == status and visits == expected
        assert result["saved_files"] == result["detail_pages"] == result["new_candidates"] == 0
        if case == "retry_after":
            visits.clear()
            assert run()["status"] == "waiting" and visits == []
    print(
        json.dumps(
            {
                "kind": kind,
                "case": case,
                "status": result["status"],
                "saved": result["saved_files"],
                "list_pages": result["list_pages"],
                "date_lookups": result["date_lookups"],
            }
        )
    )
