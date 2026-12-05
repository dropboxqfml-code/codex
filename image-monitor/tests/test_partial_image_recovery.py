"""Reopen a temporary search database in a fresh process after six of ten saves."""

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import pytest
from PIL import Image
from test_configured_search import Clock
from test_search_backlog import Panel

from image_monitor import PUBLIC_VERSION, recorded_save
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles
from image_monitor.native_probe import browser_executable
from image_monitor.search_monitor import monitor

INTERRUPTED_EXIT = 86
REJECTED_RESPONSES = {"invalid_image_bytes", "reference_changed"}
REJECTED_ORDERS = {2, 4, 7, 9}


def run_phase(root, phase, fault):
    from playwright.sync_api import sync_playwright

    clock = Clock()
    start = clock.now()
    write_faults = {"disk_full", "repeated_disk_full", "permission_denied"}
    storage_fault = fault in write_faults or fault in {
        "saved_read_denied",
        "staged_read_denied",
        "staged_wrong_image",
        "short_write",
    }
    write_failure_at = None
    if phase == "partial" and (fault in write_faults or fault == "saved_read_denied"):
        write_failure_at = 7
    elif phase == "retry_full" and fault in write_faults:
        write_failure_at = 1
    if phase == "before_due":
        clock.sleep(600)
    elif phase == "retry_full":
        clock.sleep(120)
    elif phase == "resume":
        resume_delay = {"disk_full": 120, "repeated_disk_full": 360, "permission_denied": 360}.get(
            fault, 7200
        )
        clock.sleep(resume_delay)
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture"})
    base = "https://gall.dcinside.com/board/view/?id=fixture&no="
    sources = [f"https://images.example/body-{n}.png" for n in range(1, 11)]
    withheld = set(sources[6:]) if (phase, fault) == ("partial", "response") else set()
    original = recorded_save.displayed_responses
    stamp = "2026.11.29 09:00:01"
    visits = []
    writes = 0
    original_open = Path.open
    original_write = Path.write_bytes

    def open_file(path, mode="r", *args, **kwargs):
        if mode == "rb" and phase != "resume":
            if fault == "saved_read_denied" and phase == "retry_full" and path.name == "그림 6.PNG":
                raise PermissionError(errno.EACCES, "simulated denied saved image")
            if fault == "staged_read_denied" and path.name == "body-image" and writes == 7:
                raise PermissionError(errno.EACCES, "simulated denied staged image")
        return original_open(path, mode, *args, **kwargs)

    def image_bytes(n, size=(8, 6)):
        png = BytesIO()
        Image.new("RGB", size, (n * 20, 40, 70)).save(png, format="PNG", compress_level=0)
        return png.getvalue()

    def write_bytes(path, data):
        nonlocal writes
        if path.name == "body-image":
            writes += 1
            if writes == 7 and phase == "partial":
                if fault == "staged_wrong_image":
                    other = image_bytes(1)
                    assert other != data and len(other) == len(data)
                    return original_write(path, other)
                if fault == "short_write":
                    return original_write(path, data[:8])
            if writes == write_failure_at:
                if fault == "permission_denied":
                    raise PermissionError(errno.EACCES, "simulated denied image storage")
                original_write(path, data[:8])
                raise OSError(errno.ENOSPC, "simulated full image storage")
        return original_write(path, data)

    publish = recorded_save.publish_response

    def publish_then_interrupt(*args):
        status = publish(*args)
        if (phase, fault, writes, status) == ("partial", "process_exit", 6, "body_saved"):
            os._exit(INTERRUPTED_EXIT)
        return status

    @contextmanager
    def responses(page):
        with original(page) as read:

            def captured(url):
                if url in withheld:
                    return None
                payload = read(url)
                if phase == "partial" and fault in REJECTED_RESPONSES and url in sources:
                    n = sources.index(url) + 1
                    if n in REJECTED_ORDERS:
                        data, header = payload
                        if fault == "invalid_image_bytes":
                            return data[:8], header
                        return image_bytes(n, size=(9, 6)), header
                return payload

            yield captured

    def serve(route):
        url = route.request.url
        if url in sources:
            n = sources.index(url) + 1
            name = quote(f"그림 {n}.PNG")
            route.fulfill(
                content_type="image/png",
                body=image_bytes(n),
                headers={"Content-Disposition": f"inline; filename*=UTF-8''{name}"},
            )
            return
        if url == profile.url():
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{base}{n}">글</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                for n in (22, 21)
            )
            html = f'<table class="gall_list">{rows}</table>'
        elif url in (base + "22", base + "21"):
            visits.append(url.removeprefix(base))
            photos = "".join(f'<img src="{src}">' for src in sources) if url == base + "22" else ""
            html = (
                f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{stamp}"></span>'
                f'<span class="title_subject">글</span></div><div class="write_div">{photos}</div>'
            )
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    exe = (
        str(browser_executable("chrome"))
        if sys.platform == "win32"
        else shutil.which("chromium") or shutil.which("google-chrome")
    )
    if not exe:
        raise RuntimeError("Chrome or Chromium is required")
    with sync_playwright() as driver, closing(open_profiles(root / "search.db")) as db:
        browser = driver.chromium.launch(
            executable_path=exe, args=["--disable-background-networking"]
        )
        with (
            browser.new_context(service_workers="block") as ctx,
            patch.object(recorded_save, "displayed_responses", responses),
            patch.object(Path, "open", open_file),
            patch.object(Path, "write_bytes", write_bytes),
            patch.object(recorded_save, "publish_response", publish_then_interrupt),
        ):
            ctx.route("**/*", serve)
            report = monitor(
                db, profile, ctx.new_page(), root, start, Panel(clock), now=clock.now, cycle_limit=1
            )
        browser.close()
    if storage_fault and phase != "resume":
        repeated = phase == "retry_full"
        blocked_existing = fault == "saved_read_denied" and repeated
        expected_status = "file_write_failed" if fault == "permission_denied" else "disk_full"
        if blocked_existing or fault == "staged_read_denied":
            expected_status = "file_read_denied"
        if fault in {"staged_wrong_image", "short_write"}:
            expected_status = "staged_file_mismatch"
        stopped_at = 6 if blocked_existing else 7
        expected_writes = 1 if repeated else 7
        assert (
            report["status"] == expected_status
            and visits == ["22"]
            and writes == (0 if blocked_existing else expected_writes)
        ), (report["status"], writes, report["image_save_counts"])
        item = report["last_cycle"]["post_results"][0]
        assert item["storage_stop_image_order"] == stopped_at
        assert item["storage_unattempted_images"] == 10 - stopped_at
        assert "storage_checkpoint_error" not in item
        assert report["image_save_counts"] == {
            ("already_saved" if repeated else "body_saved"): stopped_at - 1,
            expected_status: 1,
        }
        assert report["pending_candidates"] == 2 and report["queue_change"]["completed"] == 0
        assert not list((root / "saved-images").rglob("body-image"))
        return
    assert report["status"] == "monitor_completed", report["status"]
    if phase == "legacy_setup":
        assert report["pending_candidates"] == 0 and writes == 10
        return
    if phase == "before_due":
        assert visits == [] and writes == 0
        assert report["queue_change"]["retry_waiting"] == 1
        return
    if phase == "partial":
        assert visits == ["22", "21"] and report.get("response_deferred_posts") == 1, (
            report["image_save_counts"],
            report["pending_candidates"],
        )
        assert report["queue_change"]["retry_waiting"] == 1
        reason = fault if fault in REJECTED_RESPONSES else "body_response_unavailable"
        assert report["image_save_counts"] == {"body_saved": 6, reason: 4}
    else:
        assert writes == 4, f"Expected staging writes only for the four new images, got {writes}"
        if fault == "legacy_response":
            assert visits == ["22"]
        elif fault == "process_exit":
            assert sorted(visits) == ["21", "22"]
        else:
            assert visits == (["22", "21"] if storage_fault else ["22"])
            assert report["due_retry_completed"] == 1
            assert report["due_retry_verified_files"] == 6 and report["due_retry_saved_files"] == 4
        assert report["image_save_counts"] == {"already_saved": 6, "body_saved": 4}
        assert report["pending_candidates"] == 0


@pytest.mark.parametrize(
    "fault",
    [
        "response",
        "disk_full",
        "process_exit",
        "repeated_disk_full",
        "permission_denied",
        "saved_read_denied",
        "staged_read_denied",
        "staged_wrong_image",
        "short_write",
        "invalid_image_bytes",
        "reference_changed",
        "legacy_response",
    ],
)
def test_partial_image_recovery(tmp_path, fault):
    if sys.platform != "win32":
        pytest.importorskip("playwright.sync_api")
        if not (shutil.which("chromium") or shutil.which("google-chrome")):
            pytest.skip("Installed browser unavailable")
    folder = tmp_path / "saved-images" / "normal-fixture" / "post-22"

    def files():
        return {
            p.relative_to(folder).as_posix(): (
                hashlib.sha256(p.read_bytes()).hexdigest(),
                p.stat().st_mtime_ns,
            )
            for p in folder.rglob("*.PNG")
        }

    def run(phase):
        child = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), phase, str(tmp_path), fault],
            timeout=120,
        )
        expected = INTERRUPTED_EXIT if (phase, fault) == ("partial", "process_exit") else 0
        assert child.returncode == expected

    if fault == "legacy_response":
        run("legacy_setup")
        # Recreate the beta.17 inventory: the post was marked complete with six receipts
        # and four rejected responses. Only the temporary test profile is modified.
        with closing(sqlite3.connect(tmp_path / "search.db")) as db, db:
            for order in sorted(REJECTED_ORDERS):
                (stable,) = db.execute(
                    "SELECT stable_key FROM search_body_images WHERE post='22' AND body_order=?",
                    (order,),
                ).fetchone()
                reason = "reference_changed" if order % 2 else "invalid_image_bytes"
                db.execute(
                    "UPDATE image_collection_results SET outcome=? WHERE post='22'"
                    " AND stable_key=?",
                    (reason, stable),
                )
                db.execute(
                    "DELETE FROM saved_response_files WHERE post='22' AND body_order=?", (order,)
                )
                (folder / f"image-{order}" / f"그림 {order}.PNG").unlink()
            db.execute("DELETE FROM preferences WHERE key='rejected_image_response_requeue'")
    else:
        run("partial")
    before = files()
    preserved = (
        set(range(1, 11)) - REJECTED_ORDERS
        if fault in REJECTED_RESPONSES | {"legacy_response"}
        else range(1, 7)
    )
    assert set(before) == {f"image-{n}/그림 {n}.PNG" for n in preserved}
    if fault in REJECTED_RESPONSES:
        run("before_due")
        assert files() == before
    if fault in {"repeated_disk_full", "permission_denied", "saved_read_denied"}:
        run("retry_full")
        assert files() == before
    run("resume")
    after = files()
    assert set(after) == {f"image-{n}/그림 {n}.PNG" for n in range(1, 11)}
    assert all(after[name] == state for name, state in before.items())
    if fault in {"staged_wrong_image", "short_write"} | REJECTED_RESPONSES:
        for n in range(1, 11):
            with Image.open(folder / f"image-{n}" / f"그림 {n}.PNG") as img:
                assert img.getpixel((0, 0)) == (n * 20, 40, 70)
    print(
        json.dumps(
            dict(
                version=PUBLIC_VERSION,
                fault=fault,
                saved_before_restart=6,
                verified_after_restart=6,
                new_files_after_restart=4,
                staging_writes_after_restart=4,
                final_files=10,
            )
        )
    )


if __name__ == "__main__":
    run_phase(Path(sys.argv[2]), sys.argv[1], sys.argv[3])
