"""Exercise the long-run checks on one persisted queue and on-disk image slots."""

import hashlib
import json
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from test_configured_search import Clock
from test_search_backlog import Panel, seed
from test_search_list import browser as browser
from test_since_history import HEAD, POST, PROFILE, SECOND, listing
from test_windows_post_pipeline import fixture_assets

from image_monitor import recorded_save
from image_monitor.beta_monitor import (
    checkpoint,
    compare_checkpoint,
    prepare_load,
    run_trial,
    trial_summary,
)
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, preview
from image_monitor.search_monitor import monitor

PARTIAL_ROW = '<tr class="ub-content"><td class="gall_num">?</td><td class="gall_tit">?</td></tr>'


@pytest.mark.parametrize(
    "outcome",
    [
        "complete",
        "recover_503",
        "server_wait",
        "invalid_head",
        "save_partial_recovered",
        "save_partial_persistent",
        "save_partial_429",
        "persistent_partial",
        "load_trial",
        "load_quiet",
        "load_image_503",
        "load_retry",
    ],
)
def test_two_sessions_with_a_large_queue_and_a_slow_save(browser, tmp_path, monkeypatch, outcome):
    clock = Clock()
    path = tmp_path / "search-profiles.sqlite"
    first = "https://images.example/first.png"
    second = "https://images.example/second.jpg"
    assets = fixture_assets("soak")
    content = {first: assets["/render-first.png"], second: assets["/render-photo.jpg"]}
    arrivals = []
    outages = {}
    posts = []
    launches = []
    second_leg_reads = []
    quiet_first = outcome in {"load_quiet", "load_image_503"}
    delayed_post = "101" if quiet_first else "100"
    base = tmp_path / "saved-images" / "normal-comic_new6" / f"post-{delayed_post}"
    copy1 = base / "image-1" / "sample.png"
    copy2 = base / "image-2" / "sample.jpg"
    publish = recorded_save._publish_collected_file

    def slow_publish(*args):
        answer = publish(*args)
        if not arrivals and copy1.is_file():
            clock.sleep(65)
        return answer

    load_trial = quiet_first or outcome in {"load_trial", "load_retry"}
    if not load_trial:
        monkeypatch.setattr(recorded_save, "_publish_collected_file", slow_publish)

    def serve(route):
        url = route.request.url
        if not launches:
            assert load_trial and url == HEAD
            route.fulfill(
                content_type="text/html",
                body=listing(["81", "70", "79"], f'<a href="{SECOND}">2</a>'),
            )
            return
        if outcome == "recover_503":
            stage = None
            if url == HEAD and len(route.request.frame.page.context.pages) > 1:
                stage = "save_list"
            elif url == HEAD and launches == [1, 2]:
                stage = "list"
            elif url == SECOND:
                stage = "older_list"
            elif url == POST + "100":
                stage = "post"
            if stage and stage not in outages:
                outages[stage] = clock.now()
                route.fulfill(status=503, headers={"Retry-After": "180"}, body="unavailable")
                return
            if stage:
                assert clock.now() >= outages[stage] + timedelta(seconds=180)
        if url == HEAD:
            active = base
            if outcome == "load_retry" and launches == [1, 2]:
                active = base.with_name("post-101")
            if (
                (active / "image-1" / "sample.png").is_file()
                and not (active / "image-2" / "sample.jpg").exists()
                and len(route.request.frame.page.context.pages) > 1
            ):
                arrivals.append(clock.now())
                if outcome.startswith("save_partial_"):
                    if outcome == "save_partial_429" and len(arrivals) == 2:
                        route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                        return
                    # Row 101 appears only on the first read of this extra tab.
                    rows = ["101", "100"] if len(arrivals) == 1 else ["102", "100"]
                    html = listing(rows, "")
                    if len(arrivals) == 1 or outcome == "save_partial_persistent":
                        html = html.replace("</table>", PARTIAL_ROW + "</table>")
                    route.fulfill(content_type="text/html; charset=utf-8", body=html)
                    return
                if outcome == "server_wait":
                    route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                    return
                if outcome == "invalid_head":
                    route.fulfill(content_type="text/html", body="<main>unrecognized</main>")
                    return
            if outcome == "load_retry":
                # No arrival during the first pause. The second leg starts with
                # post 101, then 102 first appears between its two writes.
                heads = ["100"] if len(launches) == 1 else ["101", "100"]
                if len(arrivals) == 2:
                    heads.insert(0, "102")
            else:
                new_visible = bool(arrivals) or (quiet_first and launches == [1, 2])
                heads = ["101", "100"] if new_visible else ["100"]
            html = listing(heads, f'<a href="{SECOND}">2</a>')
            if outcome == "persistent_partial" and launches == [1, 2]:
                second_leg_reads.append(clock.now())
                if len(second_leg_reads) >= 3:
                    html = html.replace("</table>", PARTIAL_ROW + "</table>")
        elif url == SECOND:
            html = listing(["81", "79"], "<em>2</em>")
        elif url.startswith(POST):
            post = url.removeprefix(POST)
            posts.append(post)
            pictures = (
                f'<img src="{first}"><img src="{second}">'
                if post == delayed_post or (outcome == "load_retry" and post == "101")
                else ""
            )
            if quiet_first and post == "100":
                pictures = f'<img src="{first}">'
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="fx"></span>'
                '<span class="gall_date" title="2026.11.29 09:00:00"></span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div">{pictures}</div>'
            )
        elif url in content:
            if outcome == "load_image_503" and launches == [1, 2] and url == second and not outages:
                outages["image"] = clock.now()
                route.fulfill(status=503, headers={"Retry-After": "60"}, body="wait")
                return
            mime, data = content[url]
            route.fulfill(
                content_type=mime,
                body=data,
                headers={"Content-Disposition": f'inline; filename="sample{Path(url).suffix}"'},
            )
            return
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def phase(root, profile, executable, leg, accepted_at, *, exercise_save_delay=False):
        launches.append(leg)
        with closing(open_profiles(path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            return monitor(
                db,
                profile,
                ctx.new_page(),
                root,
                clock.now(),
                Panel(clock),
                now=clock.now,
                post_timer=lambda: clock.now().timestamp(),
                cycle_limit=5,
                resume_short_image_503=True,
                exercise_save_delay=exercise_save_delay,
            )

    with closing(open_profiles(path)) as db:
        preparation = None
        if load_trial:
            seed(db, PROFILE, clock.now() - timedelta(hours=12), range(1001, 2000))
            with browser.new_context() as ctx:
                ctx.route("**/*", serve)
                preparation = prepare_load(
                    db, PROFILE, ctx.new_page(), Panel(clock), clock.now(), now=clock.now
                )
            assert preparation["status"] == "pending_target_reached"
            assert (
                preparation["initial"],
                preparation["new_candidates"],
                preparation["final"],
            ) == (
                999,
                2,
                1001,
            )
            assert not db.execute("SELECT 1 FROM search_list_heads").fetchone()
        else:
            seed(db, PROFILE, clock.now() - timedelta(days=1), range(1001, 2002))
        result = run_trial(db, PROFILE, tmp_path, None, run_phase=phase, preparation=preparation)
        durable = db.execute("SELECT value FROM preferences WHERE key='next_request'").fetchone()
        if outcome.startswith("save_partial_"):
            assert len(arrivals) == 2 and arrivals[1] - arrivals[0] >= timedelta(seconds=60)
            first_leg = result["phases"][0]
            early = first_leg["last_during_save_list"]
            expected = {
                "save_partial_recovered": "recovered",
                "save_partial_persistent": "partial_page",
                "save_partial_429": "server_wait",
            }[outcome]
            assert early["partial_head"]["outcome"] == expected
            assert early["partial_head"]["first_reasons"] == {"non_numeric": 1}
            assert first_leg["during_save_new_candidates"] == (
                1 if expected == "server_wait" else 2
            )
            assert copy1.read_bytes() == content[first][1]
            if expected == "recovered":
                assert copy2.read_bytes() == content[second][1]
                assert first_leg["discoveries_between_saved_files"] == 2
                assert all(result["evidence"].values()), result
            else:
                assert result["status"] == expected and not copy2.exists()
                assert not first_leg["discoveries_between_saved_files"]
                assert db.execute(
                    "SELECT posts FROM search_list_heads WHERE scope=?", (PROFILE.identity(),)
                ).fetchone() == ('["100"]',)
                found = db.execute(
                    "SELECT post FROM search_candidates WHERE found_during_save=1 ORDER BY post"
                ).fetchall()
                assert found == ([("101",)] if expected == "server_wait" else [("101",), ("102",)])
                if expected == "server_wait":
                    from datetime import datetime

                    assert datetime.fromisoformat(durable[0]) >= arrivals[1] + timedelta(
                        seconds=600
                    )
            print(
                json.dumps(
                    {
                        "save_list_recheck": expected,
                        "new_candidates": first_leg["during_save_new_candidates"],
                        "saved_before_check": early["saved_before_check"],
                        "saved_after_check": early["saved_after_check"],
                    }
                )
            )
            return
        if outcome in {"server_wait", "invalid_head"}:
            assert launches == [1]
            assert result["status"] == (
                "server_wait" if outcome == "server_wait" else "list_requires_review"
            )
            assert copy1.is_file() and not copy2.exists()
            assert not result["evidence"]["ten_cycles"]
            assert db.execute(
                "SELECT count(*) FROM search_candidates WHERE post='100'"
            ).fetchone() == (1,)
            if outcome == "server_wait":
                from datetime import datetime

                due = datetime.fromisoformat(durable[0])
                assert due >= arrivals[0] + timedelta(seconds=600)
                mtime = copy1.stat().st_mtime_ns
                clock.sleep((due - clock.now()).total_seconds() + 1)
                with browser.new_context() as ctx:
                    ctx.route("**/*", serve)
                    resumed = preview(
                        db,
                        PROFILE,
                        ctx.new_page(),
                        accepted_at=clock.now(),
                        now=clock.now,
                        sleep=clock.sleep,
                        collect_root=tmp_path,
                        batch=True,
                        prefer_fresh=True,
                        reserve_retry_turn=True,
                    )
                retry = resumed["post_results"][0]
                assert retry["selection_reason"] == "due_retry"
                assert retry["image_save_counts"] == {"already_saved": 1, "body_saved": 1}
                assert (
                    copy1.stat().st_mtime_ns == mtime and copy2.read_bytes() == content[second][1]
                )
            return
    if outcome == "persistent_partial":
        assert launches == [1, 2] and result["status"] == "partial_page"
        assert len(second_leg_reads) == 4 and result["phases"][1]["monitor_cycles"] == 3
        assert result["phases"][1]["partial_head_cycles"] == 1
        assert result["phases"][1]["partial_heads_recovered"] == 0
        assert result["restart_files"]["unchanged"] == 2
        assert result["evidence"]["queue_accounted"] and result["evidence"]["restart_preserved"]
        assert not result["evidence"]["ten_cycles"]
        assert "non_numeric 1행" in trial_summary(result)
        return
    if outcome == "recover_503":
        assert set(outages) == {"list", "post", "save_list", "older_list"}
        assert sum(p["http_503_recovered_documents"] for p in result["phases"]) == len(outages)
        assert all(p["http_503_recovered_documents"] for p in result["phases"])
        for p in result["phases"]:
            assert (
                p["http_503_responses"]
                == p["http_503_retries"]
                == p["http_503_recovered_documents"]
            )
            assert p["last_http_503"]["outcome"] == "recovered"
            assert p["monitor_cycles"] == 5 and p["queue_accounted"]
        assert "자동 재요청" in trial_summary(result)
    if outcome == "load_image_503":
        from datetime import datetime

        first_phase, second_phase = result["phases"]
        assert "image_503_resume_kst" not in first_phase
        assert datetime.fromisoformat(second_phase["image_503_resume_kst"]) >= outages[
            "image"
        ] + timedelta(seconds=60)
        assert second_phase["first_list_requests"] == 6
        assert second_phase["monitor_cycles"] == 5 and second_phase["saved_files"] == 2
        assert all(
            result["evidence"][k] for k in ("ten_cycles", "restart_preserved", "queue_accounted")
        )
        assert result["restart_files"]["unchanged"] == 1
        assert second_phase["image_503_post_retry"] == {
            "status": "page_checked",
            "completed": True,
            "verified_files": 0,
            "saved_files": 2,
        }
        assert "중단된 글 재시도 결과 완료, 기존 파일 0장 확인, 새 파일 2장 저장" in trial_summary(
            result
        )
        return
    if outcome == "load_retry":
        assert launches == [1, 2] and len(arrivals) == 2
        assert [p["test_save_wait_seconds"] for p in result["phases"]] == [65, 65]
        assert [p["discoveries_between_saved_files"] for p in result["phases"]] == [0, 1]
        assert [p["multi_file_saves"] for p in result["phases"]] == [1, 1]
        assert all(result["evidence"].values()), result
        assert result["restart_files"]["unchanged"] == 2
        return
    assert launches == [1, 2] and len(arrivals) == 1
    if load_trial:
        waits = [p.get("test_save_wait_seconds") for p in result["phases"]]
        assert waits == ([None, 65] if outcome == "load_quiet" else [65, None])
        assert "시험용 대기 65.0초" in trial_summary(result)
    if outcome != "load_quiet":
        assert posts[:2] == ["100", "101"]
        assert posts.count("101") == 1
    assert posts.count("100") == 1
    assert copy1.read_bytes() == content[first][1] and copy2.read_bytes() == content[second][1]
    assert result["phases"][0]["queue_change"]["initial"] == 1001
    save_phase = result["phases"][1 if outcome == "load_quiet" else 0]
    assert save_phase["during_save_list_pages"] == 1
    assert save_phase["during_save_new_candidates"] == int(outcome != "load_quiet")
    assert result["restart_files"]["unchanged"] == (1 if outcome == "load_quiet" else 2)
    if outcome == "load_quiet":
        assert result["evidence"]["ten_cycles"] and result["evidence"]["restart_preserved"]
        assert not result["evidence"]["discovery_during_save"]
        assert [p["multi_file_saves"] for p in result["phases"]] == [0, 1]
        assert [p["single_file_saves"] for p in result["phases"]] == [1, 0]
    else:
        assert all(result["evidence"].values()), result
    assert "동일 파일 0장" in trial_summary(result)


def test_disk_comparison_distinguishes_new_duplicate_changed_and_unverified_files(tmp_path):
    root = tmp_path / "saved-images" / "normal-comic_new6" / "post-100"
    with closing(open_profiles(tmp_path / "db")) as db:
        for i in range(1, 6):
            data = bytes([i])
            folder = root / f"image-{i}"
            folder.mkdir(parents=True)
            (folder / "old.png").write_bytes(data)
            with db:
                db.execute(
                    "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
                    (
                        PROFILE.identity(),
                        "100",
                        f"key-{i}",
                        "chrome",
                        i,
                        "old.png",
                        hashlib.sha256(data if i < 5 else b"bad").hexdigest(),
                    ),
                )
        slots, errors = checkpoint(db, PROFILE, tmp_path)
        (root / "image-1" / "copy.png").write_bytes(b"\x01")
        (root / "image-2" / "old.png").unlink()
        (root / "image-3" / "old.png").write_bytes(b"changed")
        revision = root / "image-4" / "revision-different"
        revision.mkdir()
        (revision / "other.png").write_bytes(b"other")
        assert compare_checkpoint(slots, errors) == dict(
            baseline_files=4,
            baseline_errors=1,
            unchanged=2,
            changed_or_missing=2,
            read_errors=0,
            new_copies_in_same_slot=1,
        )


@pytest.mark.parametrize("load", [False, True])
def test_spawned_collector_observes_persisted_server_cooldown(tmp_path, load):
    import shutil
    import sys
    from datetime import UTC, datetime

    from image_monitor.native_probe import browser_executable

    if sys.platform == "win32":
        executable = browser_executable("chrome")
    else:
        chromium = shutil.which("chromium") or shutil.which("google-chrome")
        if not chromium:
            pytest.skip("Installed Chromium unavailable")
        # The worker still launches its own two browsers, including the status panel.
        executable = tmp_path / "headless-chrome"
        import shlex

        executable.write_text(f'#!/bin/sh\nexec {shlex.quote(chromium)} --headless "$@"\n')
        executable.chmod(0o700)
    with closing(open_profiles(tmp_path / "search-profiles.sqlite")) as db:
        until = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        with db:
            db.execute("INSERT INTO preferences VALUES ('next_request',?)", (until,))
        preparation = None
        if load:
            clock = Clock()
            seed(db, PROFILE, clock.now() - timedelta(days=1), range(1, 1002))
            preparation = prepare_load(db, PROFILE, None, Panel(clock), clock.now(), now=clock.now)
            assert preparation["list_pages"] == 0
        result = run_trial(db, PROFILE, tmp_path, executable, preparation=preparation)
    assert result["status"] == "waiting"
    [phase] = result["phases"]
    assert phase["list_pages"] == phase["detail_pages"] == phase["first_list_requests"] == 0
    observed = {key for key, value in result["evidence"].items() if value}
    assert observed == ({"over_1000_pending"} if load else set())


@pytest.mark.parametrize("outcome", ["resume", "partial", "cancelled", "server_wait", "new_search"])
def test_real_queue_preparation_respects_scope_and_stop_conditions(
    browser, tmp_path, monkeypatch, outcome
):
    from image_monitor import beta_monitor

    clock = Clock()
    panel = Panel(clock)
    profile = SearchProfile.parse(DEFAULTS)
    requests = []
    # An existing new-only profile starts between posts 70 and 81.
    started = clock.now() - timedelta(days=1)
    head = listing(["81", "70"], f'<a href="{SECOND}">2</a>')

    def serve(route):
        url = route.request.url
        requests.append(url)
        if outcome == "server_wait":
            route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            return
        html = head if url == HEAD else listing(["82"], "<em>2</em>")
        if outcome == "partial":
            html = html.replace("</table>", PARTIAL_ROW + "</table>")
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
        ctx.route("**/*", serve)
        page = ctx.new_page()
        if outcome != "new_search":
            seed(db, profile, started, range(1001, 2000))
        if outcome == "cancelled":
            panel.stop = True
        monkeypatch.setattr(beta_monitor, "LOAD_PAGE_LIMIT", 1)
        prep = prepare_load(db, profile, page, panel, clock.now(), now=clock.now)
        if outcome == "resume":
            assert prep["status"] == "period_page_limit" and prep["final"] == 1000
            monkeypatch.setattr(beta_monitor, "LOAD_PAGE_LIMIT", 3)
            prep = prepare_load(db, profile, page, panel, clock.now(), now=clock.now)
            assert prep["status"] == "pending_target_reached" and prep["final"] == 1001
            assert requests == [HEAD, HEAD, SECOND]
            assert db.execute(
                "SELECT count(*) FROM search_candidates WHERE post='70'"
            ).fetchone() == (0,)
            assert db.execute("SELECT started FROM search_profiles").fetchone() == (
                started.isoformat(),
            )
        elif outcome == "new_search":
            assert prep["status"] == "no_history_interval"
            assert prep["final"] == prep["initial"] == 0 and not requests
        else:
            assert (
                prep["status"]
                == {
                    "partial": "partial_page",
                    "cancelled": "cancelled",
                    "server_wait": "server_wait",
                }[outcome]
            )
            assert prep["final"] == prep["initial"] == 999
            assert len(requests) == int(outcome != "cancelled")
            result = run_trial(
                db,
                profile,
                tmp_path,
                None,
                preparation=prep,
                run_phase=lambda *a, **kw: pytest.fail("collector started"),
            )
            assert result["status"] == prep["status"]
            assert not result["phases"] and not any(result["evidence"].values())


@pytest.mark.parametrize(
    ("budget", "status", "expected", "restarts"),
    [
        (1, "period_restart", 1000, 0),
        (2, "period_page_limit", 1000, 1),
        (3, "pending_target_reached", 1001, 1),
    ],
)
def test_load_preparation_restarts_changed_boundary_within_total_page_budget(
    browser, tmp_path, monkeypatch, budget, status, expected, restarts
):
    from image_monitor import beta_monitor

    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    requests = []
    head_posts = ["81"]

    def serve(route):
        url = route.request.url
        requests.append((url, clock.now()))
        html = (
            listing(head_posts, f'<a href="{SECOND}">2</a>')
            if url == HEAD
            else listing(["100"], "<em>2</em>")
        )
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
        page = ctx.new_page()
        ctx.route("**/*", serve)
        seed(db, profile, clock.now() - timedelta(days=1), range(1001, 1999))
        monkeypatch.setattr(beta_monitor, "LOAD_PAGE_LIMIT", 1)
        first = prepare_load(db, profile, page, Panel(clock), clock.now(), now=clock.now)
        assert first["final"] == 999 and first["list_pages"] == 1
        head_posts[:] = ["82"]
        clock.sleep(180)
        monkeypatch.setattr(beta_monitor, "LOAD_PAGE_LIMIT", budget)
        prep = prepare_load(db, profile, page, Panel(clock), clock.now(), now=clock.now)
        assert (prep["status"], prep["final"], prep["list_pages"]) == (status, expected, budget)
        assert prep["initial"] == 999 and prep["new_candidates"] == expected - 999
        assert prep["history_restarts"] == restarts
        assert [u for u, _ in requests] == [HEAD, HEAD, HEAD, SECOND][: budget + 1]
        assert all(
            (b[1] - a[1]).total_seconds() >= 60
            for a, b in zip(requests, requests[1:], strict=False)
        )
        assert db.execute(
            "SELECT count(*) FROM search_candidates WHERE post IN ('81','82')"
        ).fetchone() == (2,)


@pytest.mark.parametrize("stop", ["button", "limit", "long_header", "forbidden"])
def test_monitor_retains_cooldown_when_recovery_stops(browser, tmp_path, stop):
    clock = Clock()
    panel = Panel(clock)
    starts = []

    def serve(route):
        starts.append(clock.now())
        if stop == "forbidden" and len(starts) == 2:
            route.fulfill(status=403, body="forbidden")
        else:
            seconds = 86401 if stop == "long_header" else 120
            route.fulfill(status=503, headers={"Retry-After": str(seconds)}, body="unavailable")

    if stop == "button":

        def cancel_wait(seconds):
            clock.sleep(5)
            panel.stop = True

        panel.wait = cancel_wait
    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
        ctx.route("**/*", serve)
        result = monitor(
            db, PROFILE, ctx.new_page(), tmp_path, clock.now(), panel, now=clock.now, cycle_limit=5
        )
        (due,) = db.execute("SELECT value FROM preferences WHERE key='next_request'").fetchone()
    from datetime import datetime

    expected = {
        "button": ("cancelled", "cancelled", 1),
        "limit": ("server_wait", "automatic_retry_limit", 8),
        "long_header": ("server_wait", "wait_exceeds_retry_deadline", 1),
        "forbidden": ("http_error", "http_error", 2),
    }
    status, reason, attempts = expected[stop]
    assert result["status"] == status and result["last_http_503"]["outcome"] == reason
    assert len(starts) == attempts and result["http_503_retries"] == attempts - 1
    assert (
        result["http_503_recovered_documents"]
        == result["list_pages"]
        == result["detail_pages"]
        == 0
    )
    assert datetime.fromisoformat(due) > clock.now()
    assert all((b - a).total_seconds() >= 120 for a, b in zip(starts, starts[1:], strict=False))


@pytest.mark.parametrize("outcome", ["complete", "partial", "429", "cancelled", "unknown_layout"])
def test_first_page_reread_preserves_proven_rows_and_last_complete_head(browser, tmp_path, outcome):
    clock = Clock()
    panel = Panel(clock)
    requests = []

    # Row 100 disappears on the second read. Row 101 is present only on that read.
    def serve(route):
        if route.request.url == HEAD:
            requests.append(clock.now())
            if len(requests) == 2 and outcome == "429":
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
                return
            html = listing(["100"] if len(requests) == 1 else ["101"], "")
            if len(requests) == 1 or outcome == "partial":
                html = html.replace("</table>", PARTIAL_ROW + "</table>")
            elif outcome == "unknown_layout":
                html = "<main>unknown</main>"
        elif route.request.url.startswith(POST):
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="fx"></span>'
                '<span class="gall_date" title="2026.11.29 09:00:00"></span>'
                '<span class="title_subject">사진</span></div><div class="write_div">본문</div>'
            )
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    if outcome == "cancelled":

        def stop_in_wait(seconds):
            assert len(requests) == 1
            panel.stop = True

        panel.wait = stop_in_wait
    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
        with db:
            db.execute(
                "INSERT INTO search_list_heads VALUES (?, ?, 0)", (PROFILE.identity(), '["81"]')
            )
        ctx.route("**/*", serve)
        result = monitor(
            db, PROFILE, ctx.new_page(), tmp_path, clock.now(), panel, cycle_limit=1, now=clock.now
        )
        saved_head = json.loads(db.execute("SELECT posts FROM search_list_heads").fetchone()[0])
        seen = [
            r[0]
            for r in db.execute(
                "SELECT post FROM search_candidates UNION ALL SELECT post FROM inspected_posts"
            )
        ]
        gaps = db.execute("SELECT count(*) FROM search_unresolved_windows").fetchone()[0]
    event = result["last_partial_head"]
    assert event["first_reasons"] == {"non_numeric": 1}
    assert (
        result["partial_head_cycles"] == 1
        and result["followup_pages"] == result["third_pages"] == 0
    )
    assert len(requests) == (1 if outcome == "cancelled" else 2)
    if len(requests) == 2:
        assert requests[1] - requests[0] >= timedelta(seconds=60)
    if outcome == "complete":
        assert result["status"] == "monitor_completed" and event["outcome"] == "recovered"
        assert result["partial_heads_recovered"] == 1 and saved_head == ["101"]
        assert sorted(seen) == ["100", "101"] and result["new_candidates"] == 2
        assert result["list_pages"] == 2 and result["first_list_requests"] == 1
        assert gaps == 1
    else:
        expected = {
            "partial": "partial_page",
            "429": "server_wait",
            "cancelled": "cancelled",
            "unknown_layout": "list_requires_review",
        }[outcome]
        assert result["status"] == event["outcome"] == expected
        assert result["partial_heads_recovered"] == 0 and saved_head == ["81"] and gaps == 0
        assert sorted(seen) == (["100", "101"] if outcome == "partial" else ["100"])
        assert result["detail_pages"] == 0 and result["new_candidates"] == len(seen)
        if outcome == "partial":
            assert event["second_reasons"] == event["first_reasons"]
