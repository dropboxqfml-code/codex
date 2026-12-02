"""Reopen the date checkpoint and corroborate a complete numbered date result."""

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


@pytest.mark.parametrize(
    "case",
    [
        "two",
        "three",
        "single_latest",
        "dated_overlap",
        "legacy",
        "anchor_time",
        "earlier_order",
        "earlier_time",
        "earlier_pager",
        "bad_overlap",
        "latest_missing",
        "concurrent_checkpoint",
        "wait_on_reverse",
    ],
)
def test_dated_pages_after_stop(browser, tmp_path, case):
    clock = Clock()
    scope = PROFILE.identity()
    db_path = tmp_path / "store"
    cursor = "-455"
    dated = [[106, 105], [104, 103], [102, 101]]
    if case == "two":
        dated = [dated[0], dated[1] + dated[2]]
    if case == "dated_overlap":
        dated[1].insert(0, 105)
    if case == "bad_overlap":
        dated[1].append(106)
    latest = [[107, 106, 105], [104, 103, 102, 101]]
    if case == "single_latest":
        latest = [latest[0] + latest[1]]
    if case == "latest_missing":
        latest[1].remove(103)
    days = {n: PROFILE.end if n > 103 else "2026-11-26" for n in range(101, 107)}
    days[107] = "2026-11-29"
    seen, bodies = [], []
    turn = 0
    anchor = len(dated) - 1

    def serve(route):
        u = route.request.url
        if u == LOOKUP:
            route.fulfill(json={"result": "success", "data": cursor})
            return
        if u.startswith(PREFIX):
            bodies.append(int(u.removeprefix(PREFIX)))
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                '<span class="title_subject">글</span></div><div class="write_div">글</div>'
            )
        else:
            pos = cursor if "search_pos" in u else None
            pages = dated if pos else latest
            urls = [url(n, pos) for n in range(1, len(pages) + 1)]
            n = urls.index(u) + 1
            seen.append((pos, n))
            ids = pages[n - 1].copy()
            pager = "".join(
                f"<em>{i}</em>" if i == n else f'<a href="{target}">{i}</a>'
                for i, target in enumerate(urls, 1)
            )
            if pos and turn == 1 and n == anchor:
                panel.stop = True
            if pos and turn == 2 and n == 1:
                if case == "earlier_order":
                    ids.reverse()
                if case == "earlier_pager":
                    pager += "<button hidden>다음</button>"
                if case == "concurrent_checkpoint":
                    with closing(open_profiles(db_path)) as other, other:
                        other.execute("UPDATE period_scan_progress SET page=1, search_pos='-999'")
                if case == "wait_on_reverse":
                    route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                    return
            rows = "".join(row(i, days[i]) for i in ids)
            if (
                pos
                and turn == 2
                and ((n == anchor and case == "anchor_time") or (n == 1 and case == "earlier_time"))
            ):
                rows = rows.replace("12:00:00", "12:00:01", 1)
            html = gallery(rows, pager, empty=False)
            if not pos and n == 1:
                html = date_form(PROFILE, "G", html)
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run():
        nonlocal turn, panel
        turn += 1
        seen.clear()
        panel = Panel(clock)
        with closing(open_profiles(db_path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            return scan_date_position(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                panel,
                continue_pages=True,
                now=clock.now,
            )

    panel = None
    assert run()["status"] == "cancelled" and not bodies
    with closing(open_profiles(db_path)) as db, db:
        p, raw = db.execute("SELECT page,boundary FROM period_scan_progress").fetchone()
        assert p == anchor and len(json.loads(raw)["dated_page_proofs"]) == anchor
        if case == "legacy":
            checkpoint = json.loads(raw)
            del checkpoint["dated_page_proofs"]
            db.execute("UPDATE period_scan_progress SET boundary=?", (json.dumps(checkpoint),))
    result = run()
    if case == "wait_on_reverse":
        assert result["status"] == "server_wait" and not bodies
        assert run()["status"] == "waiting" and not seen
        clock.sleep(600)
        result = run()
    ok = case in {"two", "three", "single_latest", "dated_overlap", "wait_on_reverse"}
    info = result["progress"]
    if ok:
        assert info["next_lookup_date"] == PROFILE.start
        reverse = list(range(len(dated), 0, -1))
        assert info["dated_rechecked_pages"] == reverse
        assert [n for pos, n in seen if pos] == [anchor, len(dated), *reverse]
        assert "다시 확인한 날짜 조회 쪽" in summary_ko(result)
    else:
        assert "next_lookup_date" not in info
    if case in {"earlier_order", "earlier_time", "earlier_pager"}:
        assert info["dated_page_changed"] == 1 and "1쪽이 저장 기록과 달라" in summary_ko(result)
    with closing(open_profiles(db_path)) as db:
        assert db.execute(
            "SELECT lookup_day FROM period_lookup_days WHERE scope=?", (scope,)
        ).fetchone() == (PROFILE.start if ok else PROFILE.end,)
        if case == "concurrent_checkpoint":
            assert db.execute("SELECT search_pos FROM period_scan_progress").fetchone() == ("-999",)
    if case in {"legacy", "anchor_time", "earlier_order", "earlier_time", "earlier_pager"}:
        assert run()["progress"]["next_lookup_date"] == PROFILE.start
    assert sorted(bodies) == [104, 105, 106]
