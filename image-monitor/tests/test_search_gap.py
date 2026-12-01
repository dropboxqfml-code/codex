from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
from test_configured_search import Clock
from test_search_backlog import Panel, seed
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import (
    DEFAULTS,
    SearchProfile,
    collect_backlog,
    open_profiles,
    summary_ko,
)
from image_monitor.search_gap import recover_gap
from image_monitor.search_monitor import monitor


@pytest.mark.parametrize(
    "scenario",
    [
        "connect",
        "shift",
        "foreign",
        "limited",
        "stop",
        "older_only",
        "moved",
        "seek_limited",
        "seek_stop",
        "long_seek",
        "bad_seek",
        "monitor",
        "monitor_continuous",
        "monitor_slow_post",
        "monitor_rate_limit",
        "monitor_stop",
        "session_only",
    ],
)
def test_revisit_saved_gap(browser, tmp_path, scenario):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS | {"search": "search_subject", "keyword": "사진"})
    other = SearchProfile.parse(DEFAULTS)
    path = tmp_path / "db"
    # These rows have only the five columns that alpha.55 stored.
    with closing(open_profiles(path)) as db, db:
        seed(db, profile, clock.now(), [70])
        seed(db, other, clock.now(), [])
        for key in (profile.identity(), other.identity()):
            db.execute(
                "INSERT INTO search_unresolved_windows VALUES(?,?,?,?,?)",
                (key, clock.now().isoformat(), '["40"]', '["70"]', "no_overlap_in_three_pages"),
            )
            db.execute("INSERT INTO search_list_heads VALUES(?,?,?)", (key, '["95"]', 1))
            db.execute(
                "INSERT INTO inspected_posts VALUES(?,?,?,?,?)",
                (key, "40", clock.now().isoformat(), "in_range", 0),
            )
    scheduled = scenario.startswith("monitor") or scenario == "session_only"
    if scheduled:
        with closing(open_profiles(path)) as db, db:
            db.execute(
                "UPDATE search_list_heads SET posts=? WHERE scope=?", ('["90"]', profile.identity())
            )
            db.executemany(
                "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,0)",
                [(profile.identity(), str(n), clock.now().isoformat()) for n in range(101, 121)],
            )
    pages = {1: [90, 80], 2: [72, 70, 69], 3: [69, 60, 61], 4: [50, 40, 30]}
    if scenario == "older_only":
        pages[1] = [85, 40]
    hits = []
    docs = []
    failed = False
    moved = False
    image = fixture_assets("gap")["/render-first.png"][1]
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/observed.png"
    stamp = "2026.11.29 09:00:12"

    def serve(route):
        nonlocal failed
        url = route.request.url
        if url == picture:
            route.fulfill(
                content_type="image/png",
                body=image,
                headers={"Content-Disposition": 'inline; filename="recovered.PNG"'},
            )
            return
        if url.startswith(prefix):
            post = int(url.removeprefix(prefix))
            docs.append(post)
            if scenario == "monitor_slow_post" and len(docs) == 7:
                clock.sleep(60)
                pages[1].insert(0, 99)
            body = (
                f'<img src="{picture}">'
                if post == 50 or (scenario == "monitor_continuous" and post == 99)
                else ""
            )
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body='<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamp}"></span>'
                '<span class="title_subject">사진</span>'
                f'</div><div class="write_div">{body}</div>',
            )
            return
        n = int(parse_qs(urlsplit(url).query)["page"][0])
        assert url == profile.url().replace("page=1", f"page={n}")
        hits.append(n)
        if scenario == "monitor_continuous" and n == 2 and 99 not in pages[1]:
            clock.sleep(1)
            pages[1].insert(0, 99)
        if not failed and (
            (scenario == "monitor_rate_limit" and n == 2)
            or (n == 3 and scenario == "limited")
            or (moved and n == 4 and scenario == "seek_limited")
        ):
            failed = True
            route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            return
        rows = "".join(
            f'<tr class="ub-content"><td class="gall_num">{p}</td><td class="gall_tit">'
            f'<a href="{prefix}{p}">사진</a></td><td class="gall_writer">닉</td>'
            f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
            for p in pages[n]
        )
        link = profile.url().replace("page=1", f"page={n + 1}")
        if n == 3 and scenario == "foreign":
            link = link.replace("id=comic_new6", "id=other")
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<table class="gall_list">{rows}</table>'
            f'<div class="bottom_paging_box"><a href="{link}">{n + 1}</a></div>',
        )

    with browser.new_context() as ctx:
        ctx.route("**/*", serve)
        page = ctx.new_page()
        panel = Panel(clock)

        def run():
            with closing(open_profiles(path)) as db:
                result = recover_gap(db, profile, page, panel, now=clock.now)
                assert result["saved_files"] == result["detail_pages"] == 0
                assert summary_ko(result)
                return result

        if scheduled:

            def watch(*, only=False, cycles=3):
                with closing(open_profiles(path)) as db:
                    return monitor(
                        db,
                        profile,
                        page,
                        tmp_path,
                        clock.now(),
                        panel,
                        cycle_limit=cycles,
                        post_timer=lambda: clock.now().timestamp(),
                        session_only=only,
                        now=clock.now,
                    )

            if scenario == "monitor_slow_post":
                result = watch(cycles=7)
                assert result["status"] == "monitor_completed"
                assert result["slow_post_yields"] == 1 and result["max_post_work_seconds"] == 60
                assert result["first_list_requests"] == 7
                assert docs[7] == 99 and docs.count(99) == 1
                assert hits == [1, 1, 1, 1, 1, 1, 1, 2, 1]
                assert result["gap_turns"] == 1 and result["gap_pages"] == 2
                assert result["remaining_gaps"] == 1
                return

            if scenario == "monitor_continuous":
                result = watch(cycles=10)
                assert result["status"] == "monitor_completed"
                assert result["first_list_requests"] == 10 and result["gap_turns"] == 3
                assert result["gap_pages"] == 6 and result["list_pages"] == 16
                assert result["gaps_connected"] == 1 and result["remaining_gaps"] == 0
                assert result["gap_new_candidates"] == 4
                assert result["max_first_list_interval_seconds"] == 241
                assert result["longest_interval_cycle"] == {
                    "cycle_number": 3,
                    "list_pages": 1,
                    "detail_pages": 1,
                    "gap_pages": 2,
                }
                assert docs[7] == 99 and docs.count(99) == 1
                assert result["session_post_saved_files"] >= 1
                assert hits == [1, 1, 1, 1, 2, 1, 1, 1, 2, 3, 1, 1, 1, 3, 4, 1]
                return

            if scenario == "monitor_stop":

                def stop_after_gap_first(seconds):
                    if len(hits) == 4:
                        panel.stop = True
                    else:
                        clock.sleep(seconds)

                panel.wait = stop_after_gap_first

            result = watch(only=scenario == "session_only")
            assert result["first_list_requests"] == 3
            if scenario == "session_only":
                assert result["gap_turns"] == 0 and hits == [1, 1, 1]
                return
            assert result["gap_turns"] == 1 and len(docs) == 7
            assert result["followup_pages"] == 0 and result["remaining_gaps"] == 1
            assert "미확인 구간 1회 재확인" in summary_ko(result)
            if scenario in {"monitor_rate_limit", "monitor_stop"}:
                assert result["gap_pages"] == 1 and result["list_pages"] == 4
                if scenario == "monitor_stop":
                    assert result["status"] == "cancelled" and hits == [1, 1, 1, 1]
                    panel = Panel(clock)
                else:
                    assert result["status"] == "server_wait" and hits == [1, 1, 1, 1, 2]
                    assert watch()["status"] == "waiting" and len(hits) == 5
                    clock.sleep(600)
                resumed = watch()
                assert resumed["last_gap_turn"]["resume_page"] == 1
                assert resumed["status"] == "monitor_completed"
                return
            assert hits == [1, 1, 1, 1, 2] and result["list_pages"] == 5
            assert result["gap_pages"] == 2 and result["gap_new_candidates"] == 1
            assert result["new_candidates"] == 3 and result["queue_change"]["delta"] == -4
            assert result["max_first_list_interval_seconds"] == 240
            pages[1].insert(0, 99)
            resumed = watch()
            assert docs[7] == 99 and hits[-5:] == [1, 1, 1, 2, 3]
            assert resumed["last_gap_turn"]["resume_page"] == 2
            assert resumed["gap_new_candidates"] == 2
            last = watch()
            assert hits[-5:] == [1, 1, 1, 3, 4]
            assert last["gaps_connected"] == 1 and last["remaining_gaps"] == 0
            assert last["gap_new_candidates"] == 1 and last["status"] == "monitor_completed"
            assert watch()["gap_turns"] == 0
            return

        if scenario == "stop":

            def wait(seconds):
                if len(hits) == 2:
                    panel.stop = True
                else:
                    clock.sleep(seconds)

            panel.wait = wait
        result = run()
        if scenario == "older_only":
            assert result["status"] == "gap_unconfirmed" and result["new_candidates"] == 0
            assert hits == [1] and result["remaining_gaps"] == 1
            return
        if scenario == "foreign":
            assert result["status"] == "gap_unconfirmed" and hits == [1, 2, 3]
            assert result["remaining_gaps"] == 1
            return
        if scenario in {"limited", "stop"}:
            expected = "server_wait" if scenario == "limited" else "cancelled"
            assert result["status"] == expected and result["new_candidates"] == 1
            panel = Panel(clock)
            if scenario == "limited":
                assert run()["status"] == "waiting"
                clock.sleep(600)
            assert run()["status"] == "gap_connected" and hits[-3:] == [2, 3, 4]
        else:
            assert result["status"] == "gap_continues" and result["new_candidates"] == 3
            assert hits == [1, 2, 3]
            if scenario == "shift":
                pages[3] = [48, 40]
                assert run()["status"] == "gap_restart" and hits[-1] == 3
                assert run()["status"] == "gap_connected" and hits[-3:] == [1, 2, 3]
                return
            if scenario in {"moved", "seek_limited", "seek_stop", "long_seek", "bad_seek"}:
                moved = True
                page_with_anchor = 9 if scenario in {"long_seek", "bad_seek"} else 6
                pages.update({n: [100 + page_with_anchor - n] for n in range(3, page_with_anchor)})
                pages[page_with_anchor] = [61, 60]
                pages[page_with_anchor + 1] = [50, 40, 30]
                if scenario == "seek_stop":

                    def stop_after_seek(seconds):
                        if hits[-2:] == [3, 3]:
                            panel.stop = True
                        else:
                            clock.sleep(seconds)

                    panel.wait = stop_after_seek
                result = run()
                if scenario != "moved":
                    expected = {"seek_limited": "server_wait", "seek_stop": "cancelled"}.get(
                        scenario, "gap_seeking"
                    )
                    assert result["status"] == expected and result["new_candidates"] == 0
                    assert result["remaining_gaps"] == 1
                    with closing(open_profiles(path)) as db:
                        anchor, ids, seek = db.execute(
                            "SELECT page_url,page_ids,seek_url FROM search_gap_progress"
                        ).fetchone()
                        assert "page=3" in anchor and ids == '["60", "61", "69"]'
                        next_page = 9 if scenario in {"long_seek", "bad_seek"} else 4
                        assert seek == profile.url().replace("page=1", f"page={next_page}")
                        if scenario == "bad_seek":
                            with db:
                                db.execute(
                                    "UPDATE search_gap_progress SET seek_url=?", (other.url(),)
                                )
                            before = hits.copy()
                            assert run()["status"] == "gap_restart" and hits == before
                            return
                    if scenario == "seek_limited":
                        assert run()["status"] == "waiting"
                        clock.sleep(600)
                    if scenario == "long_seek":
                        assert hits[-6:] == [3, 4, 5, 6, 7, 8]
                    panel = Panel(clock)
                    result = run()
                    assert result["resume_page"] == next_page
                else:
                    assert hits[-5:] == [3, 4, 5, 6, 7] and result["seek_pages"] == 3
                assert (
                    result["page_budget"] == 6 and result["resume_evidence"] == "checkpoint_overlap"
                )
                assert result["status"] == "gap_connected"
            else:
                result = run()
                assert result["status"] == "gap_connected" and hits == [1, 2, 3, 3, 4]
            assert result["new_candidates"] == 1
        assert run()["status"] == "no_open_gap"
        with closing(open_profiles(path)) as db:
            assert db.execute(
                "SELECT posts,unresolved FROM search_list_heads WHERE scope=?",
                (profile.identity(),),
            ).fetchone() == ('["95"]', 1)
            assert (
                db.execute(
                    "SELECT count(*) FROM search_gap_progress WHERE scope=?", (other.identity(),)
                ).fetchone()[0]
                == 0
            )
            queued = db.execute(
                "SELECT post FROM search_candidates WHERE scope=?", (profile.identity(),)
            )
            assert {int(row[0]) for row in queued} == {70, 69, 60, 61, 50}
            assert not docs
            with db:
                db.execute(
                    "INSERT INTO search_candidates(scope,post,first_seen,uncertain) "
                    "VALUES(?,?,?,0)",
                    (profile.identity(), "99", clock.now().isoformat()),
                )
            out = collect_backlog(
                db, profile, page, tmp_path, panel, connected_only=True, now=clock.now
            )
            assert set(docs) == {70, 69, 60, 61, 50}
            assert out["initial_pending"] == 5 and out["pending_candidates"] == 0
            assert out["list_pages"] == 0
            again = collect_backlog(
                db, profile, None, tmp_path, panel, connected_only=True, now=clock.now
            )
            assert again["status"] == "queue_empty"
            assert "최근 연결한 구간에 대기 글이 없습니다" in summary_ko(again)

            assert out["saved_files"] == 1 and 50 in docs
            assert next(tmp_path.rglob("recovered.PNG")).read_bytes() == image


def test_open_alpha59_gap_checkpoint(tmp_path):
    import sqlite3

    path = tmp_path / "old"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE search_gap_progress (
            scope TEXT, observed TEXT, previous_head TEXT, current_head TEXT, attempted TEXT,
            page_url TEXT, page_ids TEXT, started INTEGER, connected INTEGER,
            PRIMARY KEY(scope,observed,previous_head,current_head))""")
        db.execute(
            "INSERT INTO search_gap_progress VALUES (?,?,?,?,?,?,?,?,?)",
            ("scope", "date", "[]", "[]", "last", "page3", '["61"]', 1, 0),
        )
    for _ in range(2):
        with closing(open_profiles(path)) as db:
            assert db.execute(
                "SELECT page_url,page_ids,started,seek_url FROM search_gap_progress"
            ).fetchone() == ("page3", '["61"]', 1, None)
