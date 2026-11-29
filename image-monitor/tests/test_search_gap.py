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


@pytest.mark.parametrize(
    "scenario", ["connect", "shift", "foreign", "limited", "stop", "older_only"]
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
    pages = {1: [90, 80], 2: [72, 70, 69], 3: [69, 60, 61], 4: [50, 40, 30]}
    if scenario == "older_only":
        pages[1] = [85, 40]
    hits = []
    docs = []
    failed = False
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
            body = f'<img src="{picture}">' if post == 50 else ""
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
        if n == 3 and scenario == "limited" and not failed:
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
            out = collect_backlog(db, profile, page, tmp_path, panel, now=clock.now)
            assert out["saved_files"] == 1 and 50 in docs
            assert next(tmp_path.rglob("recovered.PNG")).read_bytes() == image
