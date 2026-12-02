"""An edited post can finish a partial date collection without replacing older bytes."""

import hashlib
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from PIL import Image
from test_configured_search import Clock
from test_date_alternating_positions import A, B
from test_date_position import LOOKUP
from test_date_position_days import row, url
from test_date_position_resume import PREFIX, PROFILE
from test_date_position_unlisted import NEWER, OLDER, head
from test_period_empty import gallery
from test_saved_name import exercise_saved_name
from test_search_backlog import Panel
from test_search_list import browser as browser

from image_monitor import recorded_save
from image_monitor.configured_search import open_profiles, summary_ko
from image_monitor.date_position import scan_date_position
from image_monitor.native_ui import WindowsUI


def png(color):
    data = BytesIO()
    Image.new("RGB", (4, 3), color).save(data, "PNG")
    return data.getvalue()


@pytest.mark.parametrize(
    "edit", ["bytes", "swap", "swap_named", "rename", "remove", "empty", "repeat", "conflict"]
)
def test_edited_post_after_partial_save(browser, tmp_path, monkeypatch, edit):
    clock = Clock()
    db_path = tmp_path / "db"
    urls = ["https://images.example/a.png", "https://images.example/b.png"]
    first, second = urls
    original = png("navy")
    payloads = {first: original, second: png("green")}
    names = {first: "photo.png", second: "other.png" if edit == "swap_named" else "photo.png"}
    images = list(urls)
    missing = {second}
    cursor = A
    visits = []
    displayed = recorded_save.displayed_responses

    @contextmanager
    def responses(page):
        with displayed(page) as read:
            yield lambda target: None if target in missing else read(target)

    monkeypatch.setattr(recorded_save, "displayed_responses", responses)

    def serve(route):
        target = route.request.url
        if target == PROFILE.url():
            html = head(NEWER + OLDER)
        elif target == LOOKUP:
            route.fulfill(json={"result": "success", "data": cursor})
            return
        elif target == url(1, cursor):
            html = gallery(row(90, PROFILE.end), "<em>1</em>", empty=False)
        elif target == PREFIX + "90":
            visits.append(cursor)
            photos = "".join(f'<img src="{u}">' for u in images)
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                f'<span class="title_subject">글</span></div><div class="write_div">{photos}</div>'
            )
        else:
            route.fulfill(
                content_type="image/png",
                body=payloads[target],
                headers={"Content-Disposition": f'inline; filename="{names[target]}"'},
            )
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run():
        with closing(open_profiles(db_path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            return scan_date_position(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                Panel(clock),
                continue_pages=True,
                now=clock.now,
            )

    def wait_until_retry():
        with closing(open_profiles(db_path)) as db:
            (due,) = db.execute(
                "SELECT retry_after_utc FROM search_candidates WHERE post='90'"
            ).fetchone()
        clock.sleep((datetime.fromisoformat(due) - clock.now()).total_seconds())

    initial = run()
    assert initial["saved_files"] == 1 and initial["collection"]["response_deferred_posts"] == 1
    [saved] = tmp_path.rglob("photo.png")
    modified = saved.stat().st_mtime_ns
    slot = saved.parent
    missing.clear()
    if edit in {"swap", "swap_named"}:
        images.reverse()
    elif edit == "rename":
        names[first] = "renamed.png"
    elif edit == "remove":
        images.remove(first)
    elif edit == "empty":
        images.clear()
    else:
        payloads[first] = png("red")
    cursor = B
    assert run()["status"] == "queue_deferred" and visits == [A]
    wait_until_retry()
    revision = (
        slot / ("revision-" + hashlib.sha256(payloads[images[0]]).hexdigest()) / names[images[0]]
        if images
        else None
    )
    if edit == "conflict":
        revision.parent.mkdir()
        revision.write_bytes(png("yellow"))
        result = run()
        assert result["status"] == "save_name_conflict" and revision.read_bytes() == png("yellow")
        with closing(open_profiles(db_path)) as db:
            assert db.execute("SELECT post FROM search_candidates").fetchall() == [("90",)]
            assert not db.execute("SELECT * FROM inspected_posts").fetchall()
            assert not db.execute("SELECT * FROM saved_response_files").fetchall()
        assert saved.read_bytes() == original and saved.stat().st_mtime_ns == modified
        return
    if edit == "repeat":
        missing.add(second)
        partial = run()
        assert partial["saved_files"] == 1 and partial["collection"]["response_deferred_posts"] == 1
        timestamp = revision.stat().st_mtime_ns
        missing.clear()
        wait_until_retry()
    final = run()
    assert final["status"] == "page_checked"
    assert final["saved_files"] == len(images) - int(edit == "repeat")
    if images:
        assert final["collection"]["revision_files"] == 1 and "revision-" in summary_ko(final)
    if edit == "repeat":
        assert revision.stat().st_mtime_ns == timestamp
        assert final["collection"]["image_save_counts"]["already_saved"] == 1
    assert saved.read_bytes() == original and saved.stat().st_mtime_ns == modified
    with closing(open_profiles(db_path)) as db:
        assert db.execute("SELECT image_count FROM inspected_posts").fetchone() == (len(images),)
        assert not db.execute("SELECT * FROM search_candidates").fetchall()
        inventory = db.execute(
            "SELECT body_order,stable_key,display_url FROM search_body_images ORDER BY body_order"
        ).fetchall()
        assert [entry[2] for entry in inventory] == images
        assert db.execute("SELECT count(*) FROM saved_response_files").fetchone() == (len(images),)
        for order, key, source in inventory:
            folder = saved.parents[1] / f"image-{order}"
            record = recorded_save.saved_response_record(db, PROFILE, "90", key, order)
            path = folder / record[0]
            assert path.name == names[source] and path.read_bytes() == payloads[source]
            if order == 1:
                assert path == revision
            comparison = recorded_save.compare_saved_file(
                folder, payloads[source], names[source], record=record
            )
            assert comparison["saved_name_comparison"] == "full_match"
            assert (
                recorded_save.compare_saved_file(
                    folder, png("white"), names[source], record=record
                )["status"]
                == "saved_bytes_changed"
            )
    assert run()["detail_pages"] == 0


def test_compare_completed_revision_with_native_dialog(browser, tmp_path, monkeypatch):
    with browser.new_context() as ctx:
        page = ctx.new_page()
        page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
        ui = MagicMock(spec=WindowsUI)
        ui.read_image_name.return_value = "render-first.png"
        assert (
            exercise_saved_name(
                tmp_path, monkeypatch, nullcontext((page, lambda: ui)), revision=True
            )
            == "full_match"
        )
        ui.read_image_name.assert_called_once()


@pytest.mark.parametrize("same_bytes", [True, False])
def test_concurrent_publication_preserves_both_responses(tmp_path, monkeypatch, same_bytes):
    wanted = png("red")
    competing = wanted if same_bytes else png("navy")
    image = dict(stable_key="key", display_url="a", body_order=1, natural_width=4, natural_height=3)
    publish = recorded_save._publish
    first = True

    def racing_publish(staged, target, evidence):
        nonlocal first
        if first:
            first = False
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(competing)
        return publish(staged, target, evidence)

    monkeypatch.setattr(recorded_save, "_publish", racing_publish)
    records = {}
    report = {"saved_files": 0}
    outcomes = recorded_save.collect_images(
        PROFILE, "90", [image], lambda _: (wanted, "p.png"), tmp_path, report, file_records=records
    )
    assert outcomes["key"] == ("already_saved" if same_bytes else "body_saved")
    slot = tmp_path / "saved-images" / recorded_save.image_folder(PROFILE, "90", 1)
    assert (slot / "p.png").read_bytes() == competing
    order, relative, digest = records["key"]
    assert order == 1 and digest == hashlib.sha256(wanted).hexdigest()
    assert (slot / relative).read_bytes() == wanted
    assert report["saved_files"] == int(not same_bytes)
