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


@pytest.mark.parametrize("end", ["stop_before_post", "stop_before_list", "server_wait"])
def test_monitor_prioritizes_new_post_and_preserves_backlog(browser, tmp_path, end):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    stamp = "2026.11.29 09:00:10"
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    image = fixture_assets("trial")["/render-first.png"][1]
    lists = []
    posts = []

    def serve(route):
        url = route.request.url
        if url == profile.url():
            lists.append(clock.now())
            ids = ["25", "24", "23", "22", "21", "20"] if len(lists) == 1 else ["27", "26", "25"]
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{prefix}{n}">그림</a></td><td class="gall_writer">닉</td>'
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
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"""
                 <div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>
                 <span class="gall_date" title="{stamp}">09:00</span>
                 <span class="title_subject">그림</span></div>
                 <div class="write_div"><img src="https://images.example/{n}"></div>""",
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
            elif end == "stop_before_list" and len(posts) == 6:
                self.stop = True
            else:
                clock.sleep(seconds)

    with browser.new_context() as ctx, closing(open_profiles(tmp_path / "db")) as db:
        ctx.route("**/*", serve)
        report = monitor(db, profile, ctx.new_page(), tmp_path, clock.now(), Panel(), now=clock.now)
        assert len(lists) == report["list_pages"] == 2
        assert (lists[1] - lists[0]).total_seconds() == 240
        assert posts[:4] == ["25", "24", "23", "27"]
        assert report["head_checks"] == {"baseline": 1, "overlap": 1}
        assert report["followup_pages"] == report["followup_new_candidates"] == 0
        assert report["new_candidates"] == 8
        if end == "server_wait":
            assert len(posts) == 4 and report["status"] == "server_wait"
            assert "다음 요청 가능 시각" in summary_ko(report)
            saved = 3
        else:
            assert report["status"] == "cancelled"
            saved = 4 if end == "stop_before_post" else 6
            assert len(posts) == saved
            if end == "stop_before_list":
                assert posts[4:] == ["22", "21"]
                assert report["final_list_check"]["list_pages"] == 0
        assert report["saved_files"] == report["detail_pages"] == saved
        assert report["image_save_counts"] == {"body_saved": saved}
        assert report["pending_candidates"] == 8 - saved
        assert db.execute("SELECT COUNT(*) FROM search_candidates").fetchone()[0] == 8 - saved
        assert len(list((tmp_path / "saved-images").rglob("name.PNG"))) == saved
