import json
from contextlib import closing

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, preview


@pytest.mark.parametrize(
    "scenario", ["overlap", "missing", "unresolved", "interrupted", "rate_limit", "upgrade"]
)
def test_followup_from_saved_head(browser, tmp_path, scenario):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS | {"search": "search_subject", "keyword": "사진"})
    first = profile.url()
    second = first.replace("page=1", "page=2")
    head = ["13", "12"]
    later = ["24", "23"]
    requests = []
    retry = scenario == "rate_limit"
    stopped = False

    def serve(route):
        nonlocal stopped
        url = route.request.url
        requests.append(url)
        if url not in (first, second):
            route.abort()
            return
        if url == second and retry:
            route.fulfill(
                status=429, content_type="text/html", body="wait", headers={"Retry-After": "600"}
            )
            return
        ids = (
            head if url == first else ["23", "22", "21", "13" if scenario != "unresolved" else "20"]
        )
        link = second if scenario != "missing" else second.replace("search_subject", "search_name")
        marker = '<span class="icon_pic" style="display:inline-block;width:9px;height:9px"></span>'
        rows = "".join(
            f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
            f'<a href="/board/view/?id=comic_new6&no={n}">'
            f"{marker if n == '22' else ''}사진</a></td>"
            f'<td class="gall_writer">작성자</td><td class="gall_date" '
            f'title="2026.11.29 09:00:10">09:00</td></tr>'
            for n in ids
        )
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<table class="gall_list">{rows}</table>'
            f'<div class="bottom_paging_box"><a href="{link}">2</a></div>',
        )

    with browser.new_context() as ctx:
        ctx.route("**/*", serve)

        def run(stop_after, *, expect_head=None):
            nonlocal stopped
            stopped = False
            initial = len(requests)

            def wait(seconds):
                nonlocal stopped
                if len(requests) - initial >= stop_after:
                    stopped = True
                else:
                    clock.sleep(seconds)

            with closing(open_profiles(tmp_path / "db")) as db:
                if expect_head:
                    assert set(
                        json.loads(db.execute("SELECT posts FROM search_list_heads").fetchone()[0])
                    ) == set(expect_head)
                page = ctx.new_page()
                try:
                    return preview(
                        db,
                        profile,
                        page,
                        now=clock.now,
                        sleep=wait,
                        collect_root=tmp_path,
                        batch=True,
                        prefer_fresh=True,
                        stop_requested=lambda: stopped,
                    )
                finally:
                    page.close()

        if scenario == "upgrade":
            with closing(open_profiles(tmp_path / "db")) as db, db:
                db.execute(
                    "INSERT INTO inspected_posts VALUES (?,?,?,?,?)",
                    (profile.identity(), "11", "2026-11-29T09:00:01+09:00", "in_range", 1),
                )
            initial = run(2)
            assert initial["head_check"] == "baseline_with_second"
            assert initial["second_page"]["new_candidates"] == 3
            assert initial["unresolved_windows"] == 0
            assert run(1)["head_check"] == "overlap" and requests == [first, second, first]
            return
        baseline = run(1)
        assert baseline["head_check"] == "baseline" and baseline["pending_candidates"] == 2
        head = later
        if scenario in ("interrupted", "rate_limit"):
            failed = run(1 if scenario == "interrupted" else 2, expect_head=["13", "12"])
            assert failed["status"] == ("cancelled" if scenario == "interrupted" else "server_wait")
            assert failed["head_check"] == "followup_pending" and failed["pending_candidates"] == 4
            if retry:
                assert run(1)["status"] == "waiting"
                clock.sleep(600)
                retry = False
        before = len(requests)
        result = run(1 if scenario == "missing" else 2, expect_head=["13", "12"])
        assert result["list_pages"] == (1 if scenario == "missing" else 2)
        assert requests[before:] == ([first] if scenario == "missing" else [first, second])
        assert result["unresolved_windows"] == int(scenario in ("unresolved", "missing"))
        if scenario == "missing":
            assert result["head_check"] == "no_verified_link"
        else:
            expected = 3 if scenario == "unresolved" else 2
            assert result["second_page"]["new_candidates"] == expected
            assert result["second_page"]["picture_marker_rows"] == 1
            assert result["picture_marker_rows"] == 1
            assert result["pending_candidates"] == 4 + expected
            assert result["head_check"] == (
                "no_overlap_in_two_pages" if scenario == "unresolved" else "overlap_on_second"
            )
        again = run(1, expect_head=later)
        assert again["head_check"] == "overlap" and again["list_pages"] == 1
        assert (
            again["new_candidates"] == 0
            and again["unresolved_windows"] == result["unresolved_windows"]
        )

        with closing(open_profiles(tmp_path / "db")) as db:
            gaps = db.execute(
                "SELECT previous_head,current_head FROM search_unresolved_windows"
            ).fetchall()
            assert len(gaps) == again["unresolved_windows"]
            if gaps:
                assert set(json.loads(gaps[0][0])) == {"13", "12"}
                assert set(json.loads(gaps[0][1])) == set(later)
