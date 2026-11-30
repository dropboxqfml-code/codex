from contextlib import closing
from datetime import datetime
from types import SimpleNamespace

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser
from test_windows_post_pipeline import serve_fixtures

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, preview, visit
from image_monitor.search_monitor import monitor


@pytest.mark.parametrize(
    ("target", "status", "retry", "expected"),
    [
        ("/board/view?no=22&id=fixture&page=2", 410, None, "same_post"),
        ("/board/view/?id=fixture&no=99", 404, None, "different_post"),
        ("/error/", 410, None, "other_page"),
        ("/error/", 404, "600", "server_wait"),
        ("/error/", 403, None, "http_error"),
    ],
)
def test_classifies_terminal_document_only_for_missing_post(
    tmp_path, target, status, retry, expected
):
    clock = Clock()
    origin = "https://gall.dcinside.com"
    response = SimpleNamespace(url=origin + target, status=status, header_value=lambda _: retry)
    page = SimpleNamespace(goto=lambda *a, **kw: response)
    with closing(open_profiles(tmp_path / "db")) as db:
        result = {"stage": "post"}
        assert not visit(
            db,
            result,
            page,
            origin + "/board/view/?id=fixture&no=22",
            now=clock.now,
            sleep=clock.sleep,
            identify_missing=True,
        )
        assert result.get("missing_response_target", result["status"]) == expected


@pytest.mark.parametrize("notice", [False, True])
def test_missing_post_does_not_end_monitor(tmp_path, browser, notice):
    clock = Clock()
    start = clock.now()
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture"})
    prefix = "https://gall.dcinside.com/board/view/?id=fixture&no="
    stamp = "2026.11.29 09:00:01"
    rows = "".join(
        f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
        f'<a href="{prefix}{n}">글</a></td><td class="gall_writer">닉</td>'
        f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
        for n in (24, 23, 22, 21)
    )
    opened = []

    class Panel:
        def stopped(self):
            return len(opened) >= 4

        def update(self, text):
            pass

        def wait(self, seconds):
            clock.sleep(seconds)

    with serve_fixtures({}) as (origin, hits), browser.new_context() as ctx:

        def serve(route):
            url = route.request.url
            if url == profile.url():
                route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body=f'<table class="gall_list">{rows}</table>',
                )
            elif url.startswith(prefix):
                n = url.removeprefix(prefix)
                opened.append(n)
                if n == "22" and opened.count(n) == 1:
                    if notice:
                        route.fulfill(
                            content_type="text/html; charset=utf-8",
                            body="<main><p role='alert'>삭제된 게시물입니다.</p></main>",
                        )
                        return
                    route.fulfill(
                        status=302, headers={"Location": origin + "/unidentified"}, body=""
                    )
                else:
                    route.fulfill(
                        content_type="text/html; charset=utf-8",
                        body=f"""
                    <div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>
                    <span class="gall_date" title="{stamp}">09:00</span>
                    <span class="title_subject">글</span></div>
                    <div class="write_div">삭제된 게시물입니다.</div>""",
                    )
            else:
                route.abort()

        ctx.route("https://**/*", serve)
        page = ctx.new_page()
        with closing(open_profiles(tmp_path / "db")) as db:
            report = monitor(db, profile, page, tmp_path, start, Panel(), now=clock.now)
            assert report["status"] == "cancelled", report
            assert opened == ["24", "23", "22", "21"]
            change = report["queue_change"]
            assert report["new_candidates"] == 4 and change["completed"] == 3
            assert change["unavailable"] == int(notice)
            assert change["retry_waiting"] == int(not notice)
            if notice:
                assert change["oldest_wait_seconds"] is None
                assert report["detail_pages"] == 3
                assert report["missing_post_outcomes"] == {"unavailable": 1}
                assert report["last_missing_post"]["http_status"] == 200
                assert report["last_missing_post"]["post_notice"] == "deleted"
                assert report["pending_candidates"] == 0
                return
            assert hits.count("/unidentified") == 1
            assert report["list_pages"] == 2 and report["detail_pages"] == 3
            assert report["pending_candidates"] == 1
            assert report["missing_post_outcomes"] == {"deferred": 1}
            assert report["last_missing_post"]["http_status"] == 404
            assert report["last_missing_post"]["missing_response_target"] == "other_page"
            row = db.execute(
                "SELECT post,unavailable,retry_after_utc FROM search_candidates"
            ).fetchone()
            assert row[:2] == ("22", 0)
            deadline = datetime.fromisoformat(row[2])
        with closing(open_profiles(tmp_path / "db")) as db:

            def check():
                return preview(
                    db,
                    profile,
                    page,
                    accepted_at=start,
                    collect_root=tmp_path,
                    batch=True,
                    now=clock.now,
                    sleep=clock.sleep,
                )

            assert check()["post_results"] == [] and opened.count("22") == 1
            clock.sleep((deadline - clock.now()).total_seconds())
            final = check()
            assert final["status"] == "page_checked" and final["pending_candidates"] == 0
            assert final["detail_pages"] == 1 and opened.count("22") == 2
