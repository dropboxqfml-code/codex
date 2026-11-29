from contextlib import closing
from datetime import timedelta
from itertools import pairwise

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import (
    DEFAULTS,
    SearchProfile,
    collect_backlog,
    open_profiles,
    summary_ko,
)


def seed(db, profile, started, ids):
    scope = profile.identity()
    with db:
        db.execute("INSERT INTO search_profiles VALUES (?,?)", (scope, started.isoformat()))
        db.executemany(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,0)",
            [(scope, str(n), started.isoformat()) for n in ids],
        )


class Panel:
    def __init__(self, clock):
        self.clock = clock
        self.stop = False
        self.updates = []

    def wait(self, seconds):
        self.clock.sleep(seconds)

    def stopped(self):
        return self.stop

    def update(self, message):
        self.updates.append(message)


@pytest.mark.parametrize("interrupt", ["none", "stop", "server_wait"])
def test_backlog_uses_saved_scope_and_resumes(browser, tmp_path, interrupt):
    clock = Clock()
    panel = Panel(clock)
    profile = SearchProfile.parse(DEFAULTS)
    other = SearchProfile.parse(DEFAULTS | {"keyword": "other"})
    initial = clock.now()
    path = tmp_path / "db"
    with closing(open_profiles(path)) as db:
        seed(db, profile, initial, range(1, 13))
        seed(db, other, initial, [99])
    clock.sleep(86400)
    image = fixture_assets("queue")["/render-first.png"][1]
    hits = []
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/photo"
    limited = False

    def serve(route):
        nonlocal limited
        if route.request.url == picture:
            route.fulfill(
                content_type="image/png",
                body=image,
                headers={"Content-Disposition": 'inline; filename="original.PNG"'},
            )
            return
        assert route.request.url.startswith(prefix)
        n = int(route.request.url.removeprefix(prefix))
        hits.append((n, clock.now()))
        if n == 2 and interrupt == "server_wait" and not limited:
            limited = True
            route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            return
        if n == 3:
            route.fulfill(status=404, body="deleted")
            return
        if n == 2 and interrupt == "stop":
            panel.stop = True
        stamp = "2026.11.28 09:00:00" if n == 4 else "2026.11.29 09:01:00"
        photo = f'<img src="{picture}">'
        if n == 2:
            photo = f'<a class="og-wrap" href="{prefix}23">{photo}</a>'
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
            f'<span class="gall_date" title="{stamp}">09:00</span>'
            '<span class="title_subject">본문</span></div>'
            f'<div class="write_div">{photo}</div>',
        )

    with browser.new_context() as ctx:
        page = ctx.new_page()
        ctx.route("**/*", serve)

        def run():
            with closing(open_profiles(path)) as db:
                result = collect_backlog(db, profile, page, tmp_path, panel, now=clock.now)
                assert result["list_pages"] == result["new_candidates"] == 0
                assert summary_ko(result)
                assert db.execute("SELECT count(*) FROM search_list_heads").fetchone()[0] == 0
                return result

        first = run()
        assert first["initial_pending"] == 12
        if interrupt == "none":
            assert first["pending_candidates"] == 2 and len(first["post_results"]) == 10
        elif interrupt == "stop":
            assert first["status"] == "cancelled" and first["pending_candidates"] == 10
            panel.stop = False
        else:
            assert first["status"] == "server_wait" and first["pending_candidates"] == 11
            assert run()["status"] == "waiting" and len(hits) == 2
            clock.sleep(600)
        remaining = run()
        if remaining["pending_candidates"]:
            remaining = run()
        assert remaining["pending_candidates"] == 0 and run()["status"] == "queue_empty"
        assert set(n for n, _ in hits) == set(range(1, 13))
        assert len(hits) == 12 + (interrupt == "server_wait")
        assert all(b[1] - a[1] >= timedelta(seconds=60) for a, b in pairwise(hits))
        files = list((tmp_path / "saved-images").rglob("original.PNG"))
        assert len(files) == 9 and all(p.read_bytes() == image for p in files)
        with closing(open_profiles(path)) as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM search_candidates WHERE scope=?", (other.identity(),)
                ).fetchone()[0]
                == 1
            )


def test_deferred_or_new_scope_needs_no_visit(tmp_path):
    clock = Clock()
    panel = Panel(clock)
    profile = SearchProfile.parse(DEFAULTS)
    with closing(open_profiles(tmp_path / "db")) as db:
        assert collect_backlog(db, profile, None, tmp_path, panel)["status"] == "queue_empty"
        assert db.execute("SELECT count(*) FROM search_profiles").fetchone()[0] == 0
        seed(db, profile, clock.now(), [1])
        with db:
            db.execute(
                "UPDATE search_candidates SET retry_after_utc=?",
                ((clock.now() + timedelta(hours=1)).isoformat(),),
            )
        out = collect_backlog(db, profile, None, tmp_path, panel, now=clock.now)
        assert out["status"] == "queue_deferred" and out["pending_candidates"] == 1
        assert "재시도 시각" in summary_ko(out)
