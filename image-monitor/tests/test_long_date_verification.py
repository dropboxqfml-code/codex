"""Verify four or more numbered date pages in bounded batches across DB reopens."""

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
        "four",
        "ten",
        "wait",
        "stop",
        "changed_dated",
        "changed_latest",
        "changed_head",
        "distant_repeat",
        "replaced",
        "cursor_change",
        "cursor_returns",
        "eleven",
        "single_latest",
        "missing_older",
        "changed_pager",
        "legacy",
    ],
)
def test_resume_long_date(browser, tmp_path, case):
    clock = Clock()
    total = 10 if case == "ten" else 11 if case == "eleven" else 4
    pages = [[200 - n, 199 - n] for n in range(total)]
    if case == "distant_repeat":
        pages[-1].append(200)
    latest = pages if case != "single_latest" else [list(range(200, 200 - total - 1, -1))]
    cursor = "-455"
    visits, bodies = [], []
    path = tmp_path / "db"
    verification = False
    interrupted = False
    last_read = None

    def serve(route):
        nonlocal interrupted, last_read
        target = route.request.url
        if target == LOOKUP:
            route.fulfill(json={"result": "success", "data": cursor})
            return
        if target.startswith(PREFIX):
            bodies.append(target)
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                '<span class="title_subject">글</span></div><div class="write_div">글</div>'
            )
        else:
            pos = cursor if "search_pos" in target else None
            source = pages if pos else latest
            urls = [url(i, pos) for i in range(1, len(source) + 1)]
            n = urls.index(target) + 1
            # Every manual run opens the latest head before submitting the date form.
            preflight = not visits
            visits.append((pos, n))
            rows = "".join(row(i, PROFILE.end if i == 200 else "2026-11-26") for i in source[n - 1])
            if verification and pos and n == total - 1 and not interrupted:
                interrupted = True
                if case == "wait":
                    route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                    return
                if case == "stop":
                    panel.stop = True
                if case == "replaced":
                    with closing(open_profiles(path)) as db, db:
                        db.execute("UPDATE period_scan_progress SET search_pos='-777'")
                if case == "changed_dated":
                    rows = rows.replace("12:00:00", "12:00:01", 1)
            if case == "changed_latest" and not pos and n == total and last_read == (None, total):
                rows = rows.replace("12:00:00", "12:00:01", 1)
            if case == "changed_head" and preflight and verification:
                rows = rows.replace("12:00:00", "12:00:01", 1)
            if case == "missing_older" and not pos and n == total:
                rows += row(99, "2026-11-25")
            if not preflight:
                last_read = (pos, n)
            pager = "".join(
                f"<em>{i}</em>" if i == n else f'<a href="{u}">{i}</a>'
                for i, u in enumerate(urls, 1)
            )
            if case == "changed_pager" and verification and pos and n == total:
                pager += "<button hidden>다음</button>"
            html = gallery(rows, pager, empty=False)
            if pos is None and n == 1:
                html = date_form(PROFILE, "G", html)
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run():
        nonlocal panel
        visits.clear()
        panel = Panel(clock)
        with closing(open_profiles(path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            r = scan_date_position(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                panel,
                continue_pages=True,
                now=clock.now,
            )
            assert len(visits[1:]) <= 3
            return r

    panel = None
    resumed = []
    retried = False
    for turn in range(30):
        result = run()
        info = result["progress"]
        if case == "legacy" and turn == 0:
            with closing(open_profiles(path)) as db, db:
                db.execute(
                    "UPDATE period_scan_progress SET boundary="
                    "json_remove(boundary, '$.dated_page_proofs')"
                )
        if case == "legacy" and turn == 1:
            assert info["status"] == "period_unconfirmed" and "next_lookup_date" not in info
            continue
        if info.get("verification_next") and not verification:
            verification = True
            assert info["verification_next"] == ("dated_reverse", total)
            assert f"날짜 조회 {total}쪽" in summary_ko(result)
            if case in {"cursor_change", "cursor_returns"}:
                cursor = "-999"
                assert run()["progress"]["date_position_changed"] and visits[1] == (cursor, 1)
                if case == "cursor_change":
                    break
                cursor = "-455"
        elif verification:
            resumed.extend(info.get("verification_reads", []))
            if result["status"] in {"cancelled", "server_wait"}:
                assert case in {"stop", "wait"} and not retried
                if case == "wait":
                    assert run()["status"] == "waiting" and not visits
                    clock.sleep(600)
                # The last completed page is durable, even though the turn was interrupted.
                result = run()
                assert visits[1] == (cursor, total - 1)
                resumed.extend(result["progress"]["verification_reads"])
                retried = True
        if info["status"] in {"period_unconfirmed", "period_restart"}:
            break
    else:
        pytest.fail("verification never finished")
    good = case in {"four", "ten", "wait", "stop", "single_latest", "legacy", "cursor_returns"}
    with closing(open_profiles(path)) as db:
        assert db.execute("SELECT lookup_day FROM period_lookup_days").fetchone() == (
            PROFILE.start if good else PROFILE.end,
        )
        if case == "replaced":
            assert db.execute("SELECT search_pos FROM period_scan_progress").fetchone() == ("-777",)
    if good:
        assert info["date_window_end"] == "long_numbered_pages"
        assert [n for phase, n in resumed if phase == "dated_reverse"] == list(range(total, 0, -1))
        assert [n for phase, n in resumed if phase == "latest_reverse"] == list(
            range(len(latest), 0, -1)
        )
    if case == "eleven":
        assert not verification
    assert bodies == [PREFIX + "200"]
