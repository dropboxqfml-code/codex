"""Track the version a native filename identified across independent search profiles."""

import hashlib
from contextlib import closing, contextmanager
from unittest.mock import MagicMock

import pytest
from test_configured_search import Clock
from test_date_edited_images import png
from test_late_name_reuse import POST
from test_search_backlog import Panel, seed
from test_search_list import browser as browser

from image_monitor import name_recovery, recorded_save
from image_monitor.configured_search import DEFAULTS, SearchProfile, collect_backlog, open_profiles
from image_monitor.image_responses import ImageResponse
from image_monitor.native_ui import WindowsUI


@pytest.mark.parametrize("suggested", ["photo.png", "우클릭.png"])
def test_header_disappears_after_post_edit(browser, tmp_path, monkeypatch, suggested):
    clock = Clock()
    db_path = tmp_path / "db"
    url = "https://images.example/p.png"
    html = (
        '<div class="gallview_head"><span class="title_subject">사진</span>'
        '<div class="gall_writer" data-nick="닉"></div>'
        '<span class="gall_date" title="2026.11.14 10:20:30">날짜</span></div>'
        f'<div class="write_div"><img src="{url}"></div>'
    )
    name = "photo.png"
    data = original = png("navy")
    header = {"Content-Disposition": f'inline; filename="{name}"'}
    ui = MagicMock(spec=WindowsUI)
    ui.read_image_name.return_value = suggested

    def serve(route):
        if route.request.url == POST:
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif route.request.url == url:
            route.fulfill(content_type="image/png", headers=header, body=data)
        else:
            route.abort()

    @contextmanager
    def native(*_):
        with browser.new_context() as ctx:
            ctx.route("**/*", serve)
            page = ctx.new_page()
            page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
            yield page, lambda: ui

    monkeypatch.setattr(name_recovery, "reference_browser", native)
    profiles = [
        SearchProfile.parse(DEFAULTS | {"keyword": word, "mode": "since", "start": "2026-11-01"})
        for word in ("원본", "수정본", "첫 보류", "둘째 보류", "나중 검색")
    ]

    def collect(profile):
        with closing(open_profiles(db_path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            seed(db, profile, clock.now(), ["17"])
            return collect_backlog(
                db, profile, ctx.new_page(), tmp_path, Panel(clock), now=clock.now
            )

    assert collect(profiles[0])["saved_files"] == 1
    stale = SearchProfile.parse(
        DEFAULTS | {"keyword": "예전 보류", "mode": "since", "start": "2026-11-01"}
    )
    old_header = header.copy()
    header.clear()
    assert collect(stale)["image_save_counts"] == {"name_unresolved": 1}
    header.update(old_header)
    data = png("red")
    digest = hashlib.sha256(data).hexdigest()
    relative = f"revision-{digest}/{name}"
    assert collect(profiles[1])["revision_files"] == 1
    slot = tmp_path / "saved-images" / recorded_save.image_folder(profiles[0], "17", 1)
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in slot.rglob(name)}
    assert {p.relative_to(slot).as_posix(): v[0] for p, v in files.items()} == {
        name: original,
        relative: data,
    }

    header.clear()
    for profile in profiles[2:4]:
        assert collect(profile)["image_save_counts"] == {"name_unresolved": 1}
    with closing(open_profiles(db_path)) as db:
        report = name_recovery.recover_names(
            db, profiles[2], None, tmp_path, now=clock.now, sleep=clock.sleep
        )
        new_file = suggested != name
        assert report["recovery_counts"] == {"body_saved" if new_file else "already_saved": 1}, (
            report
        )
        assert report["saved_files"] == int(new_file) and report["linked_name_holds"] == 1
        native_relative = f"revision-{digest}/{suggested}"
        native_file = slot / native_relative
        assert native_file.read_bytes() == data
        files.setdefault(native_file, (data, native_file.stat().st_mtime_ns))

    late = collect(profiles[4])
    assert late["reused_native_files"] == 1 and late["saved_files"] == 0
    assert late["revision_files"] == 1
    ui.read_image_name.assert_called_once()
    with closing(open_profiles(db_path)) as db:
        assert db.execute(
            "SELECT outcome FROM image_collection_results WHERE scope=?", (stale.identity(),)
        ).fetchone() == ("name_unresolved",)
        assert db.execute(
            "SELECT count(*) FROM saved_response_files WHERE scope=?", (stale.identity(),)
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT filename,relative_path,sha256 FROM native_saved_files"
        ).fetchone() == (suggested, native_relative, digest)
        for profile, body, path in zip(
            profiles, [original] + [data] * 4, [name, relative] + [native_relative] * 3, strict=True
        ):
            [(key,)] = db.execute(
                "SELECT stable_key FROM search_body_images WHERE scope=?", (profile.identity(),)
            )
            record = recorded_save.saved_response_record(db, profile, "17", key, 1)
            assert record == (path, hashlib.sha256(body).hexdigest())
            assert (
                recorded_save.compare_saved_file(
                    slot, body, path.rsplit("/", 1)[-1], record=record
                )["saved_name_comparison"]
                == "full_match"
            )
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == before for p, before in files.items())


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("revision", None),
        ("alpha126", None),
        ("response", "response_changed"),
        ("missing", "saved_file_missing"),
        ("corrupt", "saved_file_unverified"),
        ("wrong_name", "saved_file_unverified"),
        ("wrong_digest_dir", "saved_file_unverified"),
        ("traversal", "saved_file_unverified"),
        ("moved", None),
        ("disposition", None),
        ("other_browser_version", None),
    ],
)
def test_later_search_checks_exact_native_evidence(tmp_path, case, reason):
    profile = SearchProfile.parse(DEFAULTS)
    name = "photo.png"
    url = "https://images.example/p.png"
    body = png("green")
    digest = hashlib.sha256(body).hexdigest()
    relative = f"revision-{digest}/{name}"
    slot = tmp_path / "saved-images" / recorded_save.image_folder(profile, "17", 1)
    disk = slot / relative
    disk.parent.mkdir(parents=True)
    disk.write_bytes(body)
    base = slot / name
    base.write_bytes(body if case in {"alpha126", "missing", "corrupt"} else png("red"))
    if case == "missing":
        disk.unlink()
    elif case == "corrupt":
        disk.write_bytes(png("blue"))
    path = {
        "wrong_name": f"revision-{digest}/other.png",
        "wrong_digest_dir": "revision-old/photo.png",
        "traversal": "../image-1/photo.png",
    }.get(case, relative)
    db_path = tmp_path / "db"
    with closing(open_profiles(db_path)) as db, db:
        if case == "alpha126":
            db.execute("ALTER TABLE native_saved_files DROP COLUMN relative_path")
            db.execute("ALTER TABLE image_collection_results DROP COLUMN held_sha256")
        db.execute(
            """INSERT INTO native_saved_files
            (browser,version,post_url,stable_key,published,source,body_order,width,height,mime,filename,sha256)
            VALUES('chrome','current',?,'key','published',?,1,4,3,'image/png',?,?)""",
            (POST, url, name, digest),
        )
        if case != "alpha126":
            db.execute("UPDATE native_saved_files SET relative_path=?", (path,))
    image = dict(
        stable_key="key",
        display_url=url,
        body_order=2 if case == "moved" else 1,
        natural_width=4,
        natural_height=3,
    )
    with closing(open_profiles(db_path)) as db:
        candidates = recorded_save.native_file_candidates(
            db,
            profile.browser,
            "new" if case == "other_browser_version" else "current",
            POST,
            {"images": [image], "published_at": "published"},
            {
                url: ImageResponse(
                    "no_usable_name", None, url, "image/png", 200, case == "disposition"
                )
            },
        )
    records = {}
    held = {}
    report = {"saved_files": 0}
    data = png("yellow") if case == "response" else body
    outcomes = recorded_save.collect_images(
        profile,
        "17",
        [image],
        lambda _: (data, None),
        tmp_path,
        report,
        native_files=candidates,
        file_records=records,
        held_digests=held,
    )
    accepted = case in {"revision", "alpha126"}
    assert outcomes == {"key": "already_saved" if accepted else "name_unresolved"}
    assert records == (
        {"key": (1, name if case == "alpha126" else relative, digest)} if accepted else {}
    )
    assert held == ({} if accepted else {"key": hashlib.sha256(data).hexdigest()})
    assert report.get("native_reuse_hold_reasons", {}) == ({reason: 1} if reason else {})
    assert report["saved_files"] == 0
