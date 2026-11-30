import sqlite3
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.search_monitor import StatusPanel, monitor


def test_panel_accepts_stop_during_wait_and_on_close(browser):
    with browser.new_context() as ctx:
        page = ctx.new_page()
        panel = StatusPanel(page)
        panel.update("목록 확인 중")
        assert page.get_by_role("status").inner_text() == "목록 확인 중" and not panel.stopped()
        page.evaluate("setTimeout(() => document.querySelector('button').click(), 50)")
        panel.wait(3)
        assert panel.stopped()
        page.close()
        assert panel.stopped()


@pytest.mark.parametrize(
    "end", ["stop_before_post", "stop_before_list", "server_wait", "picture_priority", "bounded"]
)
def test_monitor_prioritizes_new_post_and_preserves_backlog(browser, tmp_path, end):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    stamp = "2026.11.29 09:00:10"
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    image = fixture_assets("trial")["/render-first.png"][1]
    picture_test = end == "picture_priority"
    marker = '<span class="icon_pic" style="display:inline-block;width:8px;height:8px"></span>'
    marked_ids = {"25", "21", "20"} if picture_test else set()
    if picture_test:
        # Simulate alpha.50 with two surviving queue entries, one of which reappears with a marker.
        with closing(sqlite3.connect(tmp_path / "db")) as legacy, legacy:
            legacy.execute("""CREATE TABLE search_candidates(
                scope TEXT NOT NULL, post TEXT NOT NULL, first_seen TEXT NOT NULL,
                uncertain INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                unavailable INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,post))""")
            legacy.executemany(
                "INSERT INTO search_candidates VALUES(?,?,?,0,0,0)",
                [(profile.identity(), n, "2026-11-29T00:00:00+00:00") for n in ("18", "21")],
            )
    lists = []
    posts = []

    def serve(route):
        url = route.request.url
        if url == profile.url():
            lists.append(clock.now())
            ids = ["25", "24", "23", "22", "21", "20"] if len(lists) == 1 else ["27", "26", "25"]
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{prefix}{n}">{marker if n in marked_ids else ""}'
                f'그림</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for n in ids
            )
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<table class="gall_list">{rows}</table>',
            )
        elif url.startswith(prefix):
            n = parse_qs(urlsplit(url).query)["no"][0]
            posts.append(n)
            if end == "server_wait" and n == "27":
                route.fulfill(
                    status=429,
                    body="wait",
                    content_type="text/html",
                    headers={"Retry-After": "600"},
                )
                return
            body_stamp = stamp
            if end == "bounded":
                body_stamp = {"21": "2026.11.28 23:59:59", "22": "2026.11.29 09:00:00"}.get(
                    n, stamp
                )
            picture = f'<img src="https://images.example/{n}">'
            if picture_test and n == "21":
                picture = f"<div data-ad>{picture}</div>"
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"""
                 <div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>
                 <span class="gall_date" title="{body_stamp}">09:00</span>
                 <span class="title_subject">그림</span></div>
                 <div class="write_div">{picture}</div>""",
            )
        elif url.startswith("https://images.example/"):
            route.fulfill(
                body=image,
                content_type="image/png",
                headers={"Content-Disposition": 'inline; filename="name.PNG"'},
            )
        else:
            route.abort()

    class Panel:
        stop = False

        def stopped(self):
            return self.stop

        def update(self, text):
            assert "회차" in text

        def wait(self, seconds):
            if end == "stop_before_post" and len(posts) == 4:
                self.stop = True
            elif (end == "stop_before_list" or picture_test) and len(posts) == 6:
                self.stop = True
            else:
                clock.sleep(seconds)

    with browser.new_context() as ctx, closing(open_profiles(tmp_path / "db")) as db:
        ctx.route("**/*", serve)
        if end == "bounded":
            with db:
                db.execute(
                    "INSERT INTO search_profiles VALUES (?,?)",
                    (profile.identity(), "2026-11-28T00:00:00+00:00"),
                )
            clock.sleep(0.5)
        report = monitor(
            db,
            profile,
            ctx.new_page(),
            tmp_path,
            clock.now(),
            Panel(),
            cycle_limit=2 if end in {"bounded", "server_wait", "stop_before_post"} else None,
            now=clock.now,
        )
        assert len(lists) == report["list_pages"] == 2
        assert (lists[1] - lists[0]).total_seconds() == 240
        if picture_test:
            assert posts == ["25", "21", "18", "27", "20", "24"]
            assert report["picture_marker_rows"] == 4
            assert report["picture_priority_attempts"] == 2
            assert (
                report["picture_priority_with_images"]
                == report["picture_priority_saved_files"]
                == 1
            )
            assert [t["selection_reason"] for t in report["last_cycle"]["post_results"]] == [
                "new",
                "picture",
                "queue",
            ]
            assert report["last_cycle"]["post_results"][1]["candidate_on_current_page"] is False
        else:
            assert posts[:4] == ["25", "24", "23", "27"]
        assert report["head_checks"] == {"baseline": 1, "overlap": 1}
        assert report["followup_pages"] == report["followup_new_candidates"] == 0
        assert report["new_candidates"] == (7 if picture_test else 8)
        if end == "server_wait":
            assert len(posts) == 4 and report["status"] == "server_wait"
            assert "다음 요청 가능 시각" in summary_ko(report)
            visited = 3
        else:
            if end == "bounded":
                assert report["status"] == "monitor_completed"
                assert report["monitor_cycles"] == report["cycle_limit"] == 2
                assert report["session_post_saved_files"] == 4
                assert [
                    p["session_date_decision"] for p in report["last_cycle"]["post_results"]
                ] == ["in_range", "unknown", "outside"]
                assert "4장을 저장했습니다" in summary_ko(report)
            else:
                assert report["status"] == "cancelled"
            visited = 4 if end == "stop_before_post" else 6
            assert len(posts) == visited
            if end == "stop_before_list":
                assert posts[4:] == ["22", "21"]
                assert report["final_list_check"]["list_pages"] == 0
        assert report["detail_pages"] == visited
        remaining = (9 if picture_test else 8) - visited
        saved = visited - 1 if picture_test else visited
        assert report["saved_files"] == saved
        assert report["image_save_counts"] == {"body_saved": saved}
        assert report["pending_candidates"] == remaining
        assert db.execute("SELECT COUNT(*) FROM search_candidates").fetchone()[0] == remaining
        assert len(list((tmp_path / "saved-images").rglob("name.PNG"))) == saved
