"""Exercise late image responses while a configured collector publishes files."""

import json
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from test_configured_search import Clock
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor import recorded_save
from image_monitor.beta_monitor import run_trial, trial_summary
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, preview
from image_monitor.search_monitor import monitor


@pytest.mark.parametrize(
    ("mode", "after_file", "excluded"),
    [
        ("batch", 1, False),
        ("session", 1, False),
        ("monitor", 2, False),
        ("batch", 1, True),
        ("trial_once", 1, False),
        ("trial_competing", 1, False),
        ("trial_competing_repeat", 1, False),
        ("trial_repeat", 1, False),
        ("trial_stop", 1, False),
        ("trial_long", 1, False),
        ("trial_429", 1, False),
    ],
)
def test_late_image_wait(browser, tmp_path, monkeypatch, mode, after_file, excluded):
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture"})
    post = "https://gall.dcinside.com/board/view/?id=fixture&no=22"
    images = "https://images.example/"
    failing_url = images + ("ad" if excluded else "a")
    clock = Clock()
    start = clock.now()
    clock.sleep(2)
    png = fixture_assets("collection wait")["/render-first.png"][1]
    stamp = "2026.11.29 09:00:01"
    requests = []
    failures = []
    injected = False

    competing = mode.startswith("trial_competing")
    other_post = post.replace("no=22", "no=21")
    trial_mode = mode.startswith("trial_")
    cooldown = 60 if trial_mode and mode != "trial_long" else 600
    status = 429 if mode == "trial_429" else 503
    saved_before_wait = {}

    class TrialPanel(Panel):
        def wait(self, seconds):
            if mode == "trial_stop" and self.updates[-1].startswith("본문 이미지 HTTP 503"):
                self.stop = True
            else:
                super().wait(seconds)

    def serve(route):
        url = route.request.url
        requests.append((url, clock.now()))
        if url == profile.url():
            html = f"""<table class="gall_list"><tr class="ub-content"><td class="gall_num">22</td>
            <td class="gall_tit"><a href="{post}">사진</a></td><td class="gall_writer">닉</td>
            <td class="gall_date" title="{stamp}">09:00</td></tr></table>"""
        elif url in (post, other_post):
            html = f"""<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>
            <span class="gall_date" title="{stamp}">09:00</span>
            <span class="title_subject">사진</span>
            </div><div class="write_div"><img src="{images}a"><img src="{images}b">
            <div data-ad><img src="{images}ad"></div></div>"""
            if url == other_post:
                html = (
                    html.split('<div class="write_div">')[0] + '<div class="write_div">본문</div>'
                )
        elif url.startswith(images):
            if (
                url == failing_url
                and injected
                and (not failures or mode in {"trial_repeat", "trial_competing_repeat"})
            ):
                failures.append(clock.now())
                route.fulfill(
                    status=status,
                    headers={"Retry-After": str(cooldown), "Access-Control-Allow-Origin": "*"},
                    body="wait",
                )
            else:
                route.fulfill(
                    content_type="image/png",
                    body=png,
                    headers={
                        "Content-Disposition": f'inline; filename="{url.removeprefix(images)}.png"',
                        "Cache-Control": "no-store",
                    },
                )
            return
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    publish = recorded_save._publish_collected_file

    def run(action=mode):
        with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            page = ctx.new_page()

            def publish_then_reload(root, folder, *args):
                nonlocal injected
                result = publish(root, folder, *args)
                if not injected and folder.name == f"image-{after_file}":
                    injected = True
                    if competing:
                        with db:
                            db.execute(
                                """INSERT INTO search_candidates
                                   (scope,post,first_seen,uncertain,attempts,retry_after_utc)
                                   VALUES(?, '21', ?, 0, 1, ?)""",
                                (profile.identity(), start.isoformat(), start.isoformat()),
                            )
                    for path in (tmp_path / "saved-images").rglob("*.png"):
                        saved_before_wait[path] = (path.read_bytes(), path.stat().st_mtime_ns)
                    # Reload the verified URL with a different request mode to bypass the
                    # already-decoded image. Chromium dispatches the response before returning.
                    page.evaluate(
                        """url => new Promise(resolve => {
                        const img = new Image(); img.crossOrigin = 'anonymous';
                        img.onload = img.onerror = () => resolve(true); img.src = url;
                    })""",
                        failing_url,
                    )
                return result

            monkeypatch.setattr(recorded_save, "_publish_collected_file", publish_then_reload)
            if action == "batch":
                return preview(
                    db,
                    profile,
                    page,
                    accepted_at=start,
                    now=clock.now,
                    sleep=clock.sleep,
                    collect_root=tmp_path,
                    batch=True,
                )
            report = monitor(
                db,
                profile,
                page,
                tmp_path,
                start,
                TrialPanel(clock),
                now=clock.now,
                session_only=action == "session",
                resume_short_image_503=trial_mode,
                cycle_limit=1,
            )
            if action == "monitor" and report["status"] == "server_wait":
                trial = run_trial(db, profile, tmp_path, None, run_phase=lambda *_: report)
                assert trial["phases"][0]["image_http_status"] == 503
                assert "본문 이미지 HTTP 503" in trial_summary(trial)
                assert report["next_request_kst"] in trial_summary(trial)
            return report

    first = run()
    if trial_mode:
        resumed = competing or mode in {"trial_once", "trial_repeat"}
        due = failures[0] + timedelta(seconds=cooldown)
        later = [at for url, at in requests if url == profile.url()][1:]
        assert len(later) == int(resumed) and all(at >= due for at in later)
        assert first["monitor_cycles"] == 1
        assert ("image_503_resume_kst" in first) == resumed
        assert len(saved_before_wait) == 1
        assert all(
            (p.read_bytes(), p.stat().st_mtime_ns) == original
            for p, original in saved_before_wait.items()
        )
        if competing:
            posts_after_wait = [
                url for url, at in requests if at >= due and url in (post, other_post)
            ]
            assert posts_after_wait[0] == post
        if resumed:
            post_retry = first["image_503_post_retry"]
            completed = mode in {"trial_once", "trial_competing"}
            assert post_retry == {
                "status": "page_checked" if completed else "server_wait",
                "completed": completed,
                "verified_files": int(completed),
                "saved_files": int(completed),
            }
        else:
            assert "image_503_post_retry" not in first
        if mode in {"trial_once", "trial_competing"}:
            assert first["status"] == "monitor_completed"
            assert first["saved_files"] == 2 and first["pending_candidates"] == 0
            assert first["due_retry_completed"] == first["due_retry_verified_files"] == 1
            assert "image_http_status" not in first
        else:
            assert first["status"] == ("cancelled" if mode == "trial_stop" else "server_wait")
            assert first["image_http_status"] == status and first["pending_candidates"] == 1 + int(
                competing
            )
            assert first["saved_files"] == 1
            assert datetime.fromisoformat(first["next_request_kst"]) >= failures[-1] + timedelta(
                seconds=cooldown
            )
        print(
            json.dumps(
                {
                    "image_wait_trial": mode,
                    "status": first["status"],
                    "resumed": resumed,
                    "saved": first["saved_files"],
                    "post_retry": first.get("image_503_post_retry"),
                }
            )
        )
        return
    assert len(failures) == 1
    complete = "page_checked" if mode == "batch" else "monitor_completed"
    if excluded:
        assert first["status"] == complete and first["saved_files"] == 2
        return
    assert first["status"] == "server_wait" and first["image_http_status"] == 503
    due = failures[0] + timedelta(seconds=600)
    assert datetime.fromisoformat(first["next_request_kst"]) == due
    assert first["saved_files"] == after_file and first["pending_candidates"] == 1

    def files():
        return {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in (tmp_path / "saved-images").rglob("*.png")
        }

    before = files()
    assert len(before) == after_file
    n = len(requests)
    assert run()["status"] == "waiting" and len(requests) == n
    clock.sleep(600)
    final = run("batch")
    assert requests[n][1] >= due
    assert final["status"] == "page_checked" and final["pending_candidates"] == 0
    assert (
        final["saved_files"] == 2 - after_file
        and final["image_save_counts"]["already_saved"] == after_file
    )
    after = files()
    assert len(after) == 2 and all(after[p] == fingerprint for p, fingerprint in before.items())
    print(
        json.dumps(
            {
                "late_collection": mode,
                "cooldown_seconds": 600,
                "preserved": after_file,
                "added": final["saved_files"],
            }
        )
    )
