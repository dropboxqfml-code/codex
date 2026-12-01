"""Reopen a temporary search database in a fresh process after six of ten saves."""

import hashlib
import json
import shutil
import subprocess
import sys
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from PIL import Image
from test_configured_search import Clock
from test_search_backlog import Panel

from image_monitor import PUBLIC_VERSION, recorded_save
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles
from image_monitor.native_probe import browser_executable
from image_monitor.search_monitor import monitor


def run_phase(root, phase):
    from playwright.sync_api import sync_playwright

    clock = Clock()
    start = clock.now()
    if phase == "resume":
        clock.sleep(7200)
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture"})
    base = "https://gall.dcinside.com/board/view/?id=fixture&no="
    sources = [f"https://images.example/body-{n}.png" for n in range(1, 11)]
    withheld = set(sources[6:]) if phase == "partial" else set()
    original = recorded_save.displayed_responses
    stamp = "2026.11.29 09:00:01"
    visits = []

    @contextmanager
    def responses(page):
        with original(page) as read:
            yield lambda url: None if url in withheld else read(url)

    def serve(route):
        url = route.request.url
        if url in sources:
            n = sources.index(url) + 1
            png = BytesIO()
            Image.new("RGB", (8, 6), (n * 20, 40, 70)).save(png, format="PNG")
            name = quote(f"그림 {n}.PNG")
            route.fulfill(
                content_type="image/png",
                body=png.getvalue(),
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
        ):
            ctx.route("**/*", serve)
            report = monitor(
                db, profile, ctx.new_page(), root, start, Panel(clock), now=clock.now, cycle_limit=1
            )
        browser.close()
    assert report["status"] == "monitor_completed", report["status"]
    if phase == "partial":
        assert visits == ["22", "21"] and report["response_deferred_posts"] == 1
        assert report["queue_change"]["retry_waiting"] == 1
        assert report["image_save_counts"] == {"body_saved": 6, "body_response_unavailable": 4}
    else:
        assert visits == ["22"] and report["due_retry_completed"] == 1
        assert report["due_retry_verified_files"] == 6 and report["due_retry_saved_files"] == 4
        assert report["image_save_counts"] == {"already_saved": 6, "body_saved": 4}
        assert report["pending_candidates"] == 0


def test_partial_image_recovery(tmp_path):
    if sys.platform != "win32":
        import pytest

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
        subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), phase, str(tmp_path)],
            check=True,
            timeout=120,
        )

    run("partial")
    before = files()
    assert set(before) == {f"image-{n}/그림 {n}.PNG" for n in range(1, 7)}
    run("resume")
    after = files()
    assert set(after) == {f"image-{n}/그림 {n}.PNG" for n in range(1, 11)}
    assert all(after[name] == state for name, state in before.items())
    print(
        json.dumps(
            dict(
                version=PUBLIC_VERSION,
                saved_before_restart=6,
                verified_after_restart=6,
                new_files_after_restart=4,
                final_files=10,
            )
        )
    )


if __name__ == "__main__":
    run_phase(Path(sys.argv[2]), sys.argv[1])
