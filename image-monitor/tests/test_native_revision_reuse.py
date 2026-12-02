"""Track the version a native filename identified across independent search profiles."""

import hashlib
from contextlib import closing, contextmanager
from unittest.mock import MagicMock

import pytest
from test_configured_search import Clock
from test_date_edited_images import png
from test_late_name_reuse import NAMES, POST
from test_name_trial import LocalPage
from test_search_backlog import Panel, seed
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import name_recovery, name_trial, recorded_save
from image_monitor.configured_search import (
    DEFAULTS,
    SearchProfile,
    collect_backlog,
    open_profiles,
    summary_ko,
)
from image_monitor.image_responses import ImageResponse
from image_monitor.native_ui import WindowsUI


def search_for(word):
    return SearchProfile.parse(DEFAULTS | {"keyword": word, "mode": "since", "start": "2026-11-01"})


def install_old_native_table(db, *, with_path):
    db.execute("DROP TABLE native_saved_files")
    optional_path = "relative_path TEXT," if with_path else ""
    db.execute(f"""CREATE TABLE native_saved_files (
        browser TEXT NOT NULL, version TEXT NOT NULL, post_url TEXT NOT NULL,
        stable_key TEXT NOT NULL, published TEXT NOT NULL, source TEXT NOT NULL,
        body_order INTEGER NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
        mime TEXT NOT NULL, filename TEXT NOT NULL, sha256 TEXT NOT NULL, {optional_path}
        PRIMARY KEY(browser,post_url,stable_key))""")


@pytest.fixture
def image_search_clock():
    return Clock()


@pytest.fixture
def local_image_search(browser, tmp_path, monkeypatch, image_search_clock):
    clock = image_search_clock
    db_path = tmp_path / "db"
    url = "https://images.example/p.png"
    html = (
        '<div class="gallview_head"><span class="title_subject">사진</span>'
        '<div class="gall_writer" data-nick="닉"></div>'
        '<span class="gall_date" title="2026.11.14 10:20:30">날짜</span></div>'
        f'<div class="write_div"><img src="{url}"></div>'
    )
    response = {"content_type": "image/png", "body": png("navy"), "headers": {}}
    ui = MagicMock(spec=WindowsUI)

    def serve(route):
        if route.request.url == POST:
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif route.request.url == url:
            route.fulfill(**response)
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
    monkeypatch.setattr(name_trial, "reference_browser", native)

    def collect(profile):
        with closing(open_profiles(db_path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            seed(db, profile, clock.now(), ["17"])
            return collect_backlog(
                db, profile, ctx.new_page(), tmp_path, Panel(clock), now=clock.now
            )

    def recover(profile):
        with closing(open_profiles(db_path)) as db:
            return name_recovery.recover_names(
                db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
            )

    return collect, recover, response, ui


@pytest.mark.parametrize("suggested", ["photo.png", "우클릭.png"])
def test_header_disappears_after_post_edit(tmp_path, local_image_search, suggested):
    collect, recover, response, ui = local_image_search
    db_path = tmp_path / "db"
    profiles = [
        search_for(word) for word in ("원본", "수정본", "첫 보류", "둘째 보류", "나중 검색")
    ]
    name = "photo.png"
    original = response["body"]
    header = response["headers"]
    header["Content-Disposition"] = f'inline; filename="{name}"'
    ui.read_image_name.return_value = suggested
    assert collect(profiles[0])["saved_files"] == 1
    stale = search_for("예전 보류")
    old_header = header.copy()
    header.clear()
    assert collect(stale)["image_save_counts"] == {"name_unresolved": 1}
    header.update(old_header)
    data = response["body"] = png("red")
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
    report = recover(profiles[2])
    new_file = suggested != name
    assert report["recovery_counts"] == {"body_saved" if new_file else "already_saved": 1}, report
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
            install_old_native_table(db, with_path=False)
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


@pytest.mark.parametrize(
    "case",
    [
        "edits",
        "legacy",
        "missing",
        "changed_on_disk",
        "replaced_with_current",
        "no_receipt",
        "different_source",
        "different_slot",
        "different_publication",
        "wrong_browser",
        "revision_collision",
        "empty_revision_tampered",
        "file_before_checkpoint",
        "disposition",
    ],
)
def test_native_only_edits(tmp_path, local_image_search, case):
    collect, recover, response, ui = local_image_search
    first, edited, third, later = map(search_for, ("첫 발견", "편집", "재편집", "나중"))
    name = "우클릭.png"
    ui.read_image_name.return_value = name
    original = response["body"]
    original_hash = hashlib.sha256(original).hexdigest()
    slot = tmp_path / "saved-images" / recorded_save.image_folder(first, "17", 1)
    base = slot / name
    db_path = tmp_path / "db"
    assert collect(first)["image_save_counts"] == {"name_unresolved": 1}
    assert recover(first)["saved_files"] == 1
    assert base.read_bytes() == original
    modified = base.stat().st_mtime_ns
    if case == "legacy":
        with closing(open_profiles(db_path)) as db, db:
            db.execute("DELETE FROM saved_response_files")
            db.execute("UPDATE native_saved_files SET relative_path=NULL")
            db.execute("DROP TABLE IF EXISTS legacy_native_base_files")

    data = response["body"] = png("green")
    digest = hashlib.sha256(data).hexdigest()
    revision = slot / f"revision-{digest}" / name
    assert collect(edited)["image_save_counts"] == {"name_unresolved": 1}
    if case in {
        "no_receipt",
        "different_source",
        "different_slot",
        "different_publication",
        "wrong_browser",
    }:
        with closing(open_profiles(db_path)) as db, db:
            db.execute("DELETE FROM native_saved_files")
            if case == "no_receipt":
                db.execute("DELETE FROM saved_response_files")
            else:
                table, column = {
                    "different_source": ("search_body_images", "display_url"),
                    "different_slot": ("saved_response_files", "body_order"),
                    "different_publication": ("inspected_posts", "published"),
                    "wrong_browser": ("saved_response_files", "browser"),
                }[case]
                db.execute(
                    f"UPDATE {table} SET {column}='other' WHERE scope=?", (first.identity(),)
                )
    elif case == "missing":
        base.unlink()
    elif case in {"changed_on_disk", "replaced_with_current"}:
        base.write_bytes(data if case == "replaced_with_current" else png("yellow"))
    elif case == "empty_revision_tampered":
        revision.parent.mkdir()
        base.write_bytes(png("yellow"))
    elif case in {"revision_collision", "file_before_checkpoint"}:
        revision.parent.mkdir()
        revision.write_bytes(data if case == "file_before_checkpoint" else png("black"))
    elif case == "disposition":
        response["headers"]["Content-Disposition"] = "inline"

    def fingerprint():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in slot.rglob("*") if p.is_file()}

    before = fingerprint()
    result = recover(edited)
    if case not in {"edits", "legacy", "file_before_checkpoint"}:
        assert result["recovery_counts"] == {"save_name_conflict": 1}, result
        assert result["remaining_name_holds"] == 1 and result["saved_files"] == 0
        assert fingerprint() == before
        with closing(open_profiles(db_path)) as db:
            assert db.execute(
                "SELECT count(*) FROM saved_response_files WHERE scope=?", (edited.identity(),)
            ).fetchone() == (0,)
        return
    replayed = case == "file_before_checkpoint"
    assert result["recovery_counts"] == {"already_saved" if replayed else "body_saved": 1}, result
    assert result["remaining_name_holds"] == 0 and result["saved_files"] == int(not replayed)
    assert result["revision_files"] == 1 and "revision-" in summary_ko(result)
    if replayed:
        assert fingerprint() == before
    assert revision.read_bytes() == data
    first_revision_mtime = revision.stat().st_mtime_ns
    next_data = response["body"] = png("red")
    next_hash = hashlib.sha256(next_data).hexdigest()
    second_revision = slot / f"revision-{next_hash}" / name
    assert collect(third)["image_save_counts"] == {"name_unresolved": 1}
    assert recover(third)["saved_files"] == 1
    replay = collect(later)
    assert replay["reused_native_files"] == 1 and replay["saved_files"] == 0
    assert ui.read_image_name.call_count == 3
    assert fingerprint() == {
        base: (original, modified),
        revision: (data, first_revision_mtime),
        second_revision: (next_data, second_revision.stat().st_mtime_ns),
    }
    with closing(open_profiles(db_path)) as db:
        for profile, path, sha in [
            (edited, revision, digest),
            (third, second_revision, next_hash),
            (later, second_revision, next_hash),
        ]:
            assert db.execute(
                "SELECT relative_path,sha256 FROM saved_response_files WHERE scope=?",
                (profile.identity(),),
            ).fetchone() == (path.relative_to(slot).as_posix(), sha)
        if case == "edits":
            assert db.execute(
                "SELECT relative_path,sha256 FROM saved_response_files WHERE scope=?",
                (first.identity(),),
            ).fetchone() == (name, original_hash)


@pytest.mark.parametrize("restored", ["original", "revision", "missing", "corrupt", "unknown"])
def test_server_restores_earlier_native_bytes(tmp_path, local_image_search, restored):
    collect, recover, response, ui = local_image_search
    name = "우클릭.png"
    ui.read_image_name.return_value = name
    history = []
    for index, color in enumerate(("navy", "green", "red")):
        profile = search_for(f"버전 {index}")
        data = response["body"] = png(color)
        assert collect(profile)["image_save_counts"] == {"name_unresolved": 1}
        assert recover(profile)["recovery_counts"] == {"body_saved": 1}
        digest = hashlib.sha256(data).hexdigest()
        relative = f"revision-{digest}/{name}" if index else name
        slot = tmp_path / "saved-images" / recorded_save.image_folder(profile, "17", 1)
        history.append((data, relative, slot / relative))

    response["body"], relative, target = history[0 if restored == "original" else 1]
    if restored == "missing":
        target.unlink()
    elif restored == "corrupt":
        target.write_bytes(png("black"))
    elif restored == "unknown":
        response["body"] = png("yellow")

    def snapshot():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for _, _, p in history if p.exists()}

    before = snapshot()
    late = search_for("되돌아온 글")
    report = collect(late)
    assert ui.read_image_name.call_count == 3 and report["saved_files"] == 0
    expected_reason = {
        "missing": "saved_file_missing",
        "corrupt": "saved_file_unverified",
        "unknown": "response_changed",
    }.get(restored)
    with closing(open_profiles(tmp_path / "db")) as db:
        record = db.execute(
            "SELECT relative_path,sha256 FROM saved_response_files WHERE scope=?",
            (late.identity(),),
        ).fetchone()
        if expected_reason:
            assert report["image_save_counts"] == {"name_unresolved": 1}
            assert report["native_reuse_hold_reasons"] == {expected_reason: 1}
            assert record is None
        else:
            assert report["image_save_counts"] == {"already_saved": 1}
            assert report["reused_native_files"] == 1
            assert record == (relative, hashlib.sha256(response["body"]).hexdigest())
    assert snapshot() == before


@pytest.mark.parametrize("missing_alternate", [False, True])
def test_two_observed_names_hold_other_searches(tmp_path, local_image_search, missing_alternate):
    collect, recover, response, ui = local_image_search
    first, second, pending, late, manual = map(
        search_for, ("원본", "새 이름", "대기", "다음", "수동")
    )
    ui.read_image_name.return_value = "first.png"
    assert collect(first)["image_save_counts"] == {"name_unresolved": 1}
    assert recover(first)["saved_files"] == 1
    slot = tmp_path / "saved-images" / recorded_save.image_folder(first, "17", 1)
    base = slot / "first.png"
    base.rename(slot / "held.png")
    for waiting in (second, pending):
        assert collect(waiting)["native_reuse_hold_reasons"] == {"saved_file_missing": 1}
    (slot / "held.png").rename(base)
    ui.read_image_name.return_value = "second.png"
    observed = recover(second)
    assert observed["saved_files"] == 1 and observed["linked_name_holds"] == 0
    alternate = slot / "second.png"
    assert alternate.read_bytes() == base.read_bytes() == response["body"]
    if missing_alternate:
        alternate.unlink()
    report = collect(late)
    assert report["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    assert "우클릭 이름 여러 개" in summary_ko(report)
    ui.read_image_name.return_value = "first.png"
    confirmed = recover(late)
    assert confirmed["recovery_counts"] == {"already_saved": 1}
    assert confirmed["linked_name_holds"] == 0
    assert collect(manual)["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    assert ui.read_image_name.call_count == 3
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute("SELECT count(*) FROM native_saved_files").fetchone() == (2,)
        assert db.execute(
            "SELECT outcome FROM image_collection_results WHERE scope=?", (pending.identity(),)
        ).fetchone() == ("name_unresolved",)
        assert db.execute(
            "SELECT relative_path FROM saved_response_files WHERE scope=?", (late.identity(),)
        ).fetchone() == ("first.png",)


def test_upgrade_keeps_only_fully_observed_history(tmp_path, local_image_search):
    collect, recover, response, ui = local_image_search
    first, second, third, replay, unknown = map(
        search_for, ("원본", "수정", "새 수정", "롤백", "옛 파일")
    )
    ui.read_image_name.return_value = "image.png"
    original = response["body"]
    assert collect(first)["saved_files"] == 0 and recover(first)["saved_files"] == 1
    edited = response["body"] = png("green")
    assert collect(second)["saved_files"] == 0 and recover(second)["saved_files"] == 1
    db_path = tmp_path / "db"
    with closing(open_profiles(db_path)) as db, db:
        # alpha.128 had both on-disk receipts, but retained only the latest native observation.
        row = db.execute(
            """SELECT browser,version,post_url,stable_key,published,source,body_order,width,height,
                      mime,filename,sha256,relative_path FROM native_saved_files WHERE sha256=?""",
            (hashlib.sha256(edited).hexdigest(),),
        ).fetchone()
        install_old_native_table(db, with_path=True)
        db.execute("INSERT INTO native_saved_files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
    response["body"] = png("red")
    assert collect(third)["image_save_counts"] == {"name_unresolved": 1}
    assert recover(third)["saved_files"] == 1
    response["body"] = edited
    assert collect(replay)["reused_native_files"] == 1
    response["body"] = original
    assert collect(unknown)["image_save_counts"] == {"name_unresolved": 1}
    assert ui.read_image_name.call_count == 3


@pytest.mark.parametrize(
    "field",
    [
        "browser",
        "version",
        "post_url",
        "published",
        "stable_key",
        "source",
        "body_order",
        "width",
        "height",
        "mime",
    ],
)
@pytest.mark.parametrize("stem_only", [False, True], ids=["complete", "stem"])
def test_unrelated_observation_does_not_make_a_name_ambiguous(tmp_path, field, stem_only):
    profile = search_for("기록 비교")
    source = "https://images.example/p.png"
    body = png("red")
    digest = hashlib.sha256(body).hexdigest()
    slot = tmp_path / "saved-images" / recorded_save.image_folder(profile, "17", 1)
    slot.mkdir(parents=True)
    (slot / "p.png").write_bytes(body)
    row = dict(
        browser="chrome",
        version="v",
        post_url=POST,
        stable_key="k",
        published="published",
        source=source,
        body_order=1,
        width=4,
        height=3,
        mime="image/png",
        filename="p.png",
        sha256=digest,
        relative_path="p.png",
        comparison_only=0,
        stem_only=0,
    )
    other = row | {
        field: 2 if field in {"width", "height", "body_order"} else "unrelated",
        "filename": "alias" if stem_only else "alias.png",
        "relative_path": None if stem_only else "alias.png",
        "comparison_only": int(stem_only),
        "stem_only": int(stem_only),
    }
    image = dict(
        stable_key="k", display_url=source, body_order=1, natural_width=4, natural_height=3
    )
    with closing(open_profiles(tmp_path / "db")) as db, db:
        db.executemany(
            """INSERT INTO native_saved_files
            (browser,version,post_url,stable_key,published,source,body_order,width,height,
             mime,filename,sha256,relative_path,comparison_only,stem_only) VALUES(
            :browser,:version,:post_url,:stable_key,:published,:source,:body_order,:width,:height,
            :mime,:filename,:sha256,:relative_path,:comparison_only,:stem_only)""",
            [row, other],
        )
        candidates = recorded_save.native_file_candidates(
            db,
            "chrome",
            "v",
            POST,
            {"images": [image], "published_at": "published"},
            {source: ImageResponse("no_usable_name", None, source, "image/png", 200)},
        )
    report = {"saved_files": 0}
    records = {}
    assert recorded_save.collect_images(
        profile,
        "17",
        [image],
        lambda _: (body, None),
        tmp_path,
        report,
        native_files=candidates,
        file_records=records,
    ) == {"k": "already_saved"}
    assert records["k"] == (1, "p.png", digest)


def test_non_direct_recovery_invalidates_previous_reuse(tmp_path, local_image_search):
    collect, recover, response, ui = local_image_search
    first, second, changed, late = map(search_for, ("처음", "두 번째", "간접", "이후"))
    ui.read_image_name.return_value = "picture.png"
    original = response["body"]
    assert collect(first)["saved_files"] == 0 and recover(first)["saved_files"] == 1
    response["body"] = png("green")
    assert collect(second)["saved_files"] == 0 and recover(second)["saved_files"] == 1
    response["headers"]["Content-Disposition"] = "inline"
    ui.read_image_name.return_value = "fresh.png"
    assert collect(changed)["image_save_counts"] == {"name_unresolved": 1}
    assert recover(changed)["saved_files"] == 1
    response["headers"].clear()
    response["body"] = original
    assert collect(late)["image_save_counts"] == {"name_unresolved": 1}
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute("SELECT count(*) FROM native_saved_files").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM saved_response_files").fetchone() == (3,)


@pytest.fixture
def check_saved_name(tmp_path, image_search_clock):
    def check(profile):
        image_search_clock.sleep(60)
        with closing(open_profiles(tmp_path / "db")) as db:
            return name_trial.run_name_trial(
                db,
                profile,
                None,
                tmp_path,
                saved_file=True,
                now=image_search_clock.now,
                sleep=image_search_clock.sleep,
            )

    return check


@pytest.mark.parametrize("compared", ["대조.png", "대조"])
def test_comparison_conflict_holds_other_searches(
    tmp_path, local_image_search, check_saved_name, compared
):
    collect, recover, response, ui = local_image_search
    first, saved, pending, later, manual = map(
        search_for, ("원본", "변경본", "대기", "이후", "복구")
    )
    ui.read_image_name.return_value = "old.png"
    original = response["body"]
    assert collect(first)["saved_files"] == 0 and recover(first)["saved_files"] == 1
    response["body"] = png("green")
    assert collect(saved)["saved_files"] == 0 and recover(saved)["saved_files"] == 1
    root = tmp_path / "saved-images"

    def snapshot():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}

    files = snapshot()
    ui.read_image_name.return_value = compared
    checked = check_saved_name(saved)
    assert checked["saved_name_comparison"] == "different" and checked["saved_files"] == 0, checked
    for profile in (pending, later):
        report = collect(profile)
        assert report["image_save_counts"] == {"name_unresolved": 1}
        assert report["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    assert snapshot() == files and ui.read_image_name.call_count == 3
    response["body"] = original
    assert collect(search_for("원본 복귀"))["reused_native_files"] == 1
    response["body"] = png("green")
    ui.read_image_name.return_value = "old.png"
    assert check_saved_name(saved)["saved_name_comparison"] == "full_match"
    assert collect(manual)["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    ui.read_image_name.return_value = "대조.png"
    result = recover(manual)
    assert result["saved_files"] == 1 and result["linked_name_holds"] == 0
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == state for p, state in files.items())
    with closing(open_profiles(tmp_path / "db")) as db:
        for profile in (pending, later):
            assert db.execute(
                "SELECT outcome FROM image_collection_results WHERE scope=?", (profile.identity(),)
            ).fetchone() == ("name_unresolved",)


def test_dialog_observation_does_not_claim_an_existing_path(
    tmp_path, local_image_search, check_saved_name
):
    collect, recover, response, ui = local_image_search
    saved, late, next_search = map(search_for, ("헤더 이름", "대조 후", "복구 후"))
    response["headers"]["Content-Disposition"] = 'inline; filename="from-header.png"'
    assert collect(saved)["saved_files"] == 1
    response["headers"].clear()
    ui.read_image_name.return_value = "from-dialog.png"
    assert check_saved_name(saved)["saved_name_comparison"] == "different"
    slot = tmp_path / "saved-images" / recorded_save.image_folder(saved, "17", 1)
    external = slot / "from-dialog.png"
    assert not external.exists()
    external.write_bytes(response["body"])
    modified = external.stat().st_mtime_ns
    report = collect(late)
    assert report["native_reuse_hold_reasons"] == {"native_name_without_save": 1}
    assert report["saved_files"] == 0
    recovered = recover(late)
    assert recovered["recovery_counts"] == {"already_saved": 1}
    assert collect(next_search)["reused_native_files"] == 1
    assert external.stat().st_mtime_ns == modified
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute(
            "SELECT filename,relative_path,comparison_only FROM native_saved_files"
        ).fetchall() == [("from-dialog.png", "from-dialog.png", 0)]


@pytest.mark.parametrize(
    "case,expected",
    [
        ("same", "full_match"),
        ("hidden_same", "stem_match"),
        ("hidden_other", "different"),
        ("unknown_extension", "different"),
        ("disposition", "different"),
        ("header", "different"),
        ("changed", "saved_bytes_changed"),
        ("missing", "saved_file_missing"),
        ("corrupt", "saved_file_unverified"),
        ("moved", "reference_changed"),
    ],
)
def test_comparison_requires_matching_direct_evidence(
    tmp_path, local_image_search, check_saved_name, case, expected
):
    collect, recover, response, ui = local_image_search
    first, later = map(search_for, ("처음 저장", "대조 다음"))
    original = response["body"]
    ui.read_image_name.return_value = "image.png"
    assert collect(first)["saved_files"] == 0 and recover(first)["saved_files"] == 1
    base = tmp_path / "saved-images" / recorded_save.image_folder(first, "17", 1) / "image.png"
    if case == "changed":
        response["body"] = png("red")
    elif case == "missing":
        base.unlink()
    elif case == "corrupt":
        base.write_bytes(b"not PNG")
    elif case == "moved":
        with closing(open_profiles(tmp_path / "db")) as db, db:
            db.execute("UPDATE search_body_images SET body_order=2")
    elif case in {"header", "disposition"}:
        response["headers"]["Content-Disposition"] = (
            'inline; filename="other.png"' if case == "header" else "inline"
        )

    def dialog():
        ui.browser_suggested_extension = ".png" if case in {"hidden_same", "hidden_other"} else None
        return {
            "same": "image.png",
            "hidden_same": "image",
            "hidden_other": "other",
            "unknown_extension": "other",
        }.get(case, "other.png")

    ui.read_image_name.side_effect = dialog
    checked = check_saved_name(first)
    assert checked.get("saved_name_comparison", checked["status"]) == expected, checked
    response["headers"].clear()
    response["body"] = original
    if case in {"missing", "corrupt"}:
        base.write_bytes(original)
    report = collect(later)
    if case in {"hidden_other", "unknown_extension"}:
        assert checked["native_name_ambiguous"] and "자동 재사용" in summary_ko(checked)
        assert report["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    else:
        assert report["reused_native_files"] == 1
        with closing(open_profiles(tmp_path / "db")) as db:
            assert db.execute(
                "SELECT relative_path,comparison_only FROM native_saved_files"
            ).fetchall() == [("image.png", 0)]


def test_alpha129_upgrade_keeps_saved_paths(tmp_path):
    path = tmp_path / "db"
    with closing(open_profiles(path)) as db, db:
        db.execute("ALTER TABLE native_saved_files DROP COLUMN stem_only")
        db.execute("ALTER TABLE native_saved_files DROP COLUMN comparison_only")
        db.executemany(
            """INSERT INTO native_saved_files VALUES
            ('chrome','v','post','key','published','source',1,4,3,'image/png',?,?,?)""",
            [
                ("original.png", "hash1", None),
                ("revision.png", "hash2", "revision-hash2/revision.png"),
            ],
        )
    for _ in range(2):
        with closing(open_profiles(path)) as db:
            assert db.execute(
                "SELECT filename,COALESCE(relative_path,filename),comparison_only"
                " FROM native_saved_files ORDER BY filename"
            ).fetchall() == [
                ("original.png", "original.png", 0),
                ("revision.png", "revision-hash2/revision.png", 0),
            ]


@pytest.mark.parametrize("recovered,conflict", [("회의.v2.png", False), ("회의.png", True)])
def test_hidden_stem_before_first_native_save(
    tmp_path, local_image_search, check_saved_name, recovered, conflict
):
    collect, recover, response, ui = local_image_search
    saved, waiting, manual, later = map(search_for, ("헤더", "보류", "수동", "이후"))
    response["headers"]["Content-Disposition"] = 'inline; filename="header.png"'
    assert collect(saved)["saved_files"] == 1
    response["headers"].clear()
    ui.read_image_name.return_value = "회의.v2"
    for _ in range(2):
        checked = check_saved_name(saved)
        assert checked["saved_name_comparison"] == "different"
        assert not checked.get("native_name_ambiguous")
    folder = tmp_path / "saved-images" / recorded_save.image_folder(saved, "17", 1)
    assert [p.name for p in folder.iterdir()] == ["header.png"]
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute(
            "SELECT filename,stem_only,relative_path FROM native_saved_files"
        ).fetchall() == [("회의.v2", 1, None)]
    for profile in (waiting, manual):
        assert collect(profile)["native_reuse_hold_reasons"] == {"native_extension_unconfirmed": 1}
    ui.read_image_name.return_value = recovered
    result = recover(manual)
    assert result["saved_files"] == 1 and result["linked_name_holds"] == int(not conflict)
    assert (folder / recovered).read_bytes() == response["body"]
    replay = collect(later)
    if conflict:
        assert replay["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    else:
        assert replay["reused_native_files"] == 1


@pytest.mark.parametrize(
    "display,accepted,conflict",
    [
        ("사진.v2", True, False),
        ("사진", True, True),
        ("사진.V2", True, True),
        ("aux .v2", False, False),
        ("dir/name", False, False),
        ("end.", False, False),
        ("😀" * 126, False, False),
        (" 😀", True, True),
    ],
    ids=[
        "matching_dotted",
        "prefix",
        "case",
        "reserved",
        "path",
        "trailing_dot",
        "utf16_limit",
        "leading_space",
    ],
)
def test_partial_dialog_text_against_a_saved_name(
    tmp_path, local_image_search, check_saved_name, display, accepted, conflict
):
    collect, recover, _, ui = local_image_search
    saved, later = map(search_for, ("원본", "대조 다음"))
    ui.read_image_name.return_value = "사진.v2.png"
    assert collect(saved)["saved_files"] == 0 and recover(saved)["saved_files"] == 1
    ui.read_image_name.return_value = display
    result = check_saved_name(saved)
    assert (
        result["status"] == "saved_name_checked"
        and bool(result.get("native_name_ambiguous")) == conflict
    )
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute(
            "SELECT filename,relative_path FROM native_saved_files WHERE stem_only"
        ).fetchall() == ([(display, None)] if accepted else [])
    report = collect(later)
    if conflict:
        assert report["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    else:
        assert report["reused_native_files"] == 1


def test_alpha130_upgrade_keeps_comparison_only_name(tmp_path):
    path = tmp_path / "db"
    with closing(open_profiles(path)) as db, db:
        db.execute("ALTER TABLE native_saved_files DROP COLUMN stem_only")
        db.execute("""INSERT INTO native_saved_files VALUES
            ('chrome','v','post','key','published','source',1,4,3,'image/png','other.png','hash',NULL,1)""")
    for _ in range(2):
        with closing(open_profiles(path)) as db:
            assert db.execute(
                "SELECT filename,relative_path,comparison_only,stem_only FROM native_saved_files"
            ).fetchall() == [("other.png", None, 1, 0)]


@pytest.mark.parametrize("stored", ["photo.png.png", "photo.png"])
def test_visible_image_suffix_can_be_part_of_the_verified_stem(
    tmp_path, local_image_search, check_saved_name, stored
):
    collect, recover, response, ui = local_image_search
    saved, manual, later = map(search_for, ("연속 확장자", "복구", "이후"))
    response["headers"]["Content-Disposition"] = 'inline; filename="photo.png.png"'
    assert collect(saved)["saved_files"] == 1
    response["headers"].clear()
    ui.read_image_name.return_value = "photo.png"
    assert check_saved_name(saved)["saved_name_comparison"] == "stem_match"
    assert collect(manual)["native_reuse_hold_reasons"] == {"native_extension_unconfirmed": 1}
    folder = tmp_path / "saved-images" / recorded_save.image_folder(saved, "17", 1)
    first = folder / "photo.png.png"
    stamp = first.stat().st_mtime_ns
    ui.read_image_name.return_value = stored
    if stored == "photo.png":
        for _ in range(2):
            result = recover(manual)
            assert result["recovery_counts"] == {"name_unresolved": 1}, result
            assert result["possible_hidden_suffixes"] == 1 and "마지막 확장자" in summary_ko(result)
            assert result["remaining_name_holds"] == 1 and result["linked_name_holds"] == 0
        assert collect(search_for("여전히 보류"))["native_reuse_hold_reasons"] == {
            "native_extension_unconfirmed": 1
        }
        assert not (folder / stored).exists()
        ui.read_image_name.return_value = "photo.png.png"
    assert recover(manual)["recovery_counts"] == {"already_saved": 1}
    assert collect(later)["reused_native_files"] == 1
    assert list(folder.iterdir()) == [first] and first.stat().st_mtime_ns == stamp
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute(
            "SELECT filename,relative_path FROM native_saved_files WHERE NOT stem_only"
        ).fetchall() == [("photo.png.png", "photo.png.png")]


@pytest.mark.parametrize(
    "fields,conflict",
    [
        (["photo", "photo.png"], False),
        (["photo", "other"], True),
        (["photo.png", "photo.png.png", "photo"], True),
    ],
)
def test_partial_observations_wait_for_a_complete_name(tmp_path, fields, conflict):
    target = ("17", POST, "key", "https://images.example/p.png", 4, 3, "date")
    with closing(open_profiles(tmp_path / "db")) as db, db:
        for field in fields:
            ambiguous = recorded_save.record_native_name(
                db, "chrome", "v", target, 1, "image/png", field, "digest", stem_only=True
            )
        assert ambiguous == conflict
        assert (
            recorded_save.record_native_name(
                db,
                "chrome",
                "v",
                target,
                1,
                "image/png",
                "photo.png",
                "digest",
                relative="photo.png",
            )
            == conflict
        )


@pytest.mark.parametrize("display,conflict", [("원본.v2", False), ("다른이름", True)])
def test_recovery_stem_affects_next_search(tmp_path, local_image_search, display, conflict):
    collect, recover, response, ui = local_image_search
    saved, pending, waiting, later = map(search_for, ("저장", "복구", "대기", "다음"))
    ui.read_image_name.return_value = "원본.v2.png"
    assert collect(saved)["saved_files"] == 0 and recover(saved)["saved_files"] == 1
    slot = tmp_path / "saved-images" / recorded_save.image_folder(saved, "17", 1)
    path = slot / "원본.v2.png"
    backup = tmp_path / "backup"
    path.rename(backup)
    for profile in (pending, waiting):
        assert collect(profile)["native_reuse_hold_reasons"] == {"saved_file_missing": 1}
    backup.rename(path)
    stamp = path.stat().st_mtime_ns
    ui.read_image_name.return_value = display
    for _ in range(2):
        result = recover(pending)
        assert result["recovery_counts"] == {"name_unresolved": 1}, result
        assert result["saved_files"] == result["linked_name_holds"] == 0
        assert result["remaining_name_holds"] == 1
    replay = collect(later)
    if conflict:
        assert replay["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}, replay
    else:
        assert replay["reused_native_files"] == 1
    assert list(slot.iterdir()) == [path]
    assert path.stat().st_mtime_ns == stamp and path.read_bytes() == response["body"]
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute(
            "SELECT filename,relative_path FROM native_saved_files WHERE stem_only"
        ).fetchall() == [(display, None)]
        for profile in (waiting, pending):
            assert db.execute(
                "SELECT outcome,held_sha256 FROM image_collection_results WHERE scope=?",
                (profile.identity(),),
            ).fetchone() == ("name_unresolved", hashlib.sha256(response["body"]).hexdigest())


def test_recovery_stem_uses_live_revision_instead_of_held_digest(tmp_path, local_image_search):
    collect, recover, response, ui = local_image_search
    saved, pending, restored, revised = map(
        search_for, ("저장", "변경본 보류", "원본 복귀", "변경본 재검색")
    )
    ui.read_image_name.return_value = "original.png"
    assert collect(saved)["saved_files"] == 0 and recover(saved)["saved_files"] == 1
    original = response["body"]
    changed = response["body"] = png("green")
    assert collect(pending)["native_reuse_hold_reasons"] == {"response_changed": 1}
    response["body"] = original
    ui.read_image_name.return_value = "another"
    result = recover(pending)
    assert result["conflicting_recovery_stems"] == 1 and result["remaining_name_holds"] == 1
    assert collect(restored)["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    response["body"] = changed
    assert collect(revised)["native_reuse_hold_reasons"] == {"response_changed": 1}
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute(
            "SELECT sha256,relative_path FROM native_saved_files WHERE stem_only"
        ).fetchone() == (hashlib.sha256(original).hexdigest(), None)
        assert db.execute(
            "SELECT held_sha256 FROM image_collection_results WHERE scope=?", (pending.identity(),)
        ).fetchone() == (hashlib.sha256(changed).hexdigest(),)
    ui.read_image_name.return_value = "original.png"
    assert recover(pending)["revision_files"] == 1
    assert collect(search_for("변경본 재사용"))["reused_native_files"] == 1


@pytest.mark.parametrize("full,conflict", [("photo.v2.png", False), ("photo.png", True)])
def test_recovery_stem_before_any_saved_file(tmp_path, local_image_search, full, conflict):
    collect, recover, _, ui = local_image_search
    pending, waiting, later = map(search_for, ("첫 보류", "다음 보류", "재검색"))
    assert collect(pending)["image_save_counts"] == {"name_unresolved": 1}
    ui.read_image_name.return_value = "photo.v2"
    result = recover(pending)
    assert result["observed_recovery_stems"] == 1
    assert "확장자 미확인" in summary_ko(result) and "photo.v2" not in str(result)
    assert result["saved_files"] == 0 and not (tmp_path / "saved-images").exists()
    assert collect(waiting)["native_reuse_hold_reasons"] == {"native_extension_unconfirmed": 1}
    ui.read_image_name.return_value = full
    fixed = recover(pending)
    assert fixed["saved_files"] == 1 and fixed["linked_name_holds"] == int(not conflict)
    check = collect(later)
    if conflict:
        assert check["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    else:
        assert check["reused_native_files"] == 1


@pytest.mark.parametrize(
    "case",
    [
        "header",
        "disposition",
        "missing_body",
        "read_error",
        "payload_header",
        "wrong_order",
        "reserved",
        "path",
    ],
)
def test_recovery_stem_requires_a_usable_direct_response(
    tmp_path, local_image_search, monkeypatch, case
):
    collect, recover, response, ui = local_image_search
    pending, later = map(search_for, ("보류", "새 검색"))
    assert collect(pending)["image_save_counts"] == {"name_unresolved": 1}
    ui.read_image_name.return_value = {"path": "dir/invalid", "reserved": "NUL"}.get(case, "view")
    if case in {"header", "disposition"}:
        response["headers"]["Content-Disposition"] = (
            'inline; filename="new.png"' if case == "header" else "inline"
        )
    if case == "wrong_order":
        with closing(open_profiles(tmp_path / "db")) as db, db:
            db.execute("UPDATE search_body_images SET body_order=2")
    if case in {"missing_body", "read_error", "payload_header"}:

        @contextmanager
        def unavailable(*_):
            def read(_):
                if case == "read_error":
                    raise name_recovery.BrowserError("response expired")
                return (response["body"], "header.png") if case == "payload_header" else None

            yield read

        monkeypatch.setattr(name_recovery, "displayed_responses", unavailable)
    result = recover(pending)
    expected = "reference_changed" if case == "wrong_order" else "name_unresolved"
    assert result["recovery_counts"] == {expected: 1} and result["remaining_name_holds"] == 1
    assert not result.get("observed_recovery_stems") and not (tmp_path / "saved-images").exists()
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute("SELECT count(*) FROM native_saved_files").fetchone() == (0,)
    response["headers"].clear()
    replay = collect(later)
    assert replay["saved_files"] == 0 and not replay.get("native_reuse_hold_reasons")


def test_recovery_stem_retries_after_checkpoint_error(tmp_path, local_image_search, monkeypatch):
    import sqlite3

    collect, recover, _, ui = local_image_search
    pending = search_for("중단")
    assert collect(pending)["image_save_counts"] == {"name_unresolved": 1}
    ui.read_image_name.return_value = "partial"
    persist = name_recovery.record_native_name

    def interrupted(*args, **kwargs):
        persist(*args, **kwargs)
        error = sqlite3.OperationalError("injected storage failure")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(name_recovery, "record_native_name", interrupted)
        result = recover(pending)
    assert result["status"] == "disk_full" and result["storage_stop_image_order"] == 1
    assert result["remaining_name_holds"] == 1 and not result.get("observed_recovery_stems")
    with closing(open_profiles(tmp_path / "db")) as db:
        assert db.execute("SELECT count(*) FROM native_saved_files").fetchone() == (0,)
    assert recover(pending)["observed_recovery_stems"] == 1
    assert collect(search_for("재개 후"))["native_reuse_hold_reasons"] == {
        "native_extension_unconfirmed": 1
    }


def test_recovery_stem_ignores_redirected_bytes(browser, tmp_path, monkeypatch):
    profile = search_for("리디렉션")
    clock = Clock()
    assets = fixture_assets("보류 이미지 시험")
    for leaf in NAMES:
        assets["/final/" + leaf] = assets["/" + leaf]
    ui = MagicMock(spec=WindowsUI)
    ui.read_image_name.return_value = "partial"
    with serve_fixtures(assets) as (origin, hits), closing(open_profiles(tmp_path / "db")) as db:
        with browser.new_context() as ctx:
            seed(db, profile, clock.now(), ["17"])
            collected = collect_backlog(
                db,
                profile,
                LocalPage(ctx.new_page(), POST, origin),
                tmp_path,
                Panel(clock),
                now=clock.now,
            )
            assert collected["image_save_counts"] == {"name_unresolved": 3}

        @contextmanager
        def redirected(*_):
            with browser.new_context() as ctx:
                page = ctx.new_page()
                page.add_init_script(
                    "document.addEventListener('contextmenu', e=>e.preventDefault())"
                )
                page.route(
                    origin + "/render-*",
                    lambda route: route.fulfill(
                        status=302,
                        headers={"Location": "/final/" + route.request.url.rsplit("/", 1)[1]},
                    ),
                )
                yield LocalPage(page, POST, origin), lambda: ui

        monkeypatch.setattr(name_recovery, "reference_browser", redirected)
        result = name_recovery.recover_names(
            db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
        )
        assert (
            result["recovery_counts"] == {"name_unresolved": 3}
            and ui.read_image_name.call_count == 3
        )
        assert all("/final/" + name in hits for name in NAMES)
        assert not result.get("observed_recovery_stems")
        assert db.execute("SELECT count(*) FROM native_saved_files").fetchone() == (0,)


@pytest.mark.parametrize(
    "revision,visible", [(False, "photo.png"), (True, "photo.png"), (True, "sample_%25.jpg")]
)
def test_header_receipt_prevents_shorter_recovery_without_a_comparison(
    tmp_path, local_image_search, revision, visible
):
    collect, recover, response, ui = local_image_search
    base, saved, pending, other = map(search_for, ("원본", "현재", "복구", "다른 보류"))
    full = visible + ".png"
    response["headers"]["Content-Disposition"] = f'inline; filename="{full}"'
    if revision:
        assert collect(base)["saved_files"] == 1
        response["body"] = png("green")
    assert collect(saved)["saved_files"] == 1
    slot = tmp_path / "saved-images" / recorded_save.image_folder(saved, "17", 1)
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in slot.rglob("*") if p.is_file()}
    response["headers"].clear()
    assert collect(pending)["saved_files"] == 0
    ui.read_image_name.return_value = visible
    result = recover(pending)
    assert result["remaining_name_holds"] == 1 and result["observed_recovery_stems"] == 1
    assert not result["saved_files"] and not result["linked_name_holds"]
    assert collect(other)["native_reuse_hold_reasons"] == {"native_extension_unconfirmed": 1}
    ui.read_image_name.return_value = full
    confirmed = recover(pending)
    assert (
        confirmed["recovery_counts"] == {"already_saved": 1} and confirmed["linked_name_holds"] == 1
    )
    replay = collect(search_for("다시 검색"))
    assert replay["reused_native_files"] == 1 and replay.get("revision_files", 0) == int(revision)
    assert {
        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in slot.rglob("*") if p.is_file()
    } == files


@pytest.mark.parametrize("restored", [True, False])
def test_native_longer_name_keeps_shorter_recovery_on_hold(tmp_path, local_image_search, restored):
    collect, recover, _, ui = local_image_search
    saved, pending, later = map(search_for, ("저장", "복구", "재검색"))
    full = "사진.png.png"
    ui.read_image_name.return_value = full
    assert collect(saved)["saved_files"] == 0 and recover(saved)["saved_files"] == 1
    slot = tmp_path / "saved-images" / recorded_save.image_folder(saved, "17", 1)
    path = slot / full
    backup = tmp_path / "backup"
    path.rename(backup)
    assert collect(pending)["native_reuse_hold_reasons"] == {"saved_file_missing": 1}
    if restored:
        backup.rename(path)
    ui.read_image_name.return_value = "사진.png"
    result = recover(pending)
    assert (
        result["recovery_counts"] == {"name_unresolved": 1} and result["remaining_name_holds"] == 1
    )
    assert not (slot / "사진.png").exists()
    replay = collect(later)
    if restored:
        assert replay["reused_native_files"] == 1
    else:
        assert replay["native_reuse_hold_reasons"] == {"saved_file_missing": 1}


def test_existing_short_receipt_and_long_header_need_confirmation(
    tmp_path, local_image_search, check_saved_name
):
    collect, recover, response, ui = local_image_search
    shorter, longer, pending, later = map(
        search_for, ("기존 짧은 이름", "긴 이름", "재검색", "이후")
    )
    ui.read_image_name.return_value = "photo.png"
    assert collect(shorter)["saved_files"] == 0 and recover(shorter)["saved_files"] == 1
    assert collect(search_for("긴 이름 발견 전"))["reused_native_files"] == 1
    response["headers"]["Content-Disposition"] = 'inline; filename="photo.png.png"'
    assert collect(longer)["saved_files"] == 1
    response["headers"].clear()
    slot = tmp_path / "saved-images" / recorded_save.image_folder(shorter, "17", 1)
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in slot.rglob("*") if p.is_file()}
    assert {p.name for p in files} == {"photo.png", "photo.png.png"}
    assert check_saved_name(shorter)["saved_name_comparison"] == "full_match"
    assert collect(pending)["native_reuse_hold_reasons"] == {"native_extension_unconfirmed": 1}
    assert recover(pending)["recovery_counts"] == {"name_unresolved": 1}
    ui.read_image_name.return_value = "photo.png.png"
    assert recover(pending)["recovery_counts"] == {"already_saved": 1}
    assert collect(later)["native_reuse_hold_reasons"] == {"native_name_ambiguous": 1}
    assert {
        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in slot.rglob("*") if p.is_file()
    } == files


def test_other_revision_can_use_a_complete_short_name(tmp_path, local_image_search):
    collect, recover, response, ui = local_image_search
    saved, pending, later = map(search_for, ("저장", "수정", "수정 재검색"))
    response["headers"]["Content-Disposition"] = 'inline; filename="photo.png.png"'
    assert collect(saved)["saved_files"] == 1
    response["headers"].clear()
    response["body"] = png("orange")
    assert collect(pending)["saved_files"] == 0
    ui.read_image_name.return_value = "photo.png"
    assert recover(pending)["saved_files"] == 1
    assert collect(later)["reused_native_files"] == 1


@pytest.mark.parametrize(
    "change",
    [
        "post",
        "post_url",
        "stable_key",
        "source",
        "order",
        "width",
        "height",
        "published",
        "browser",
        "digest",
        "path",
        "header",
        "decision",
        "case",
    ],
)
def test_only_matching_header_receipts_explain_a_shorter_field(tmp_path, change):
    target = ("17", POST, "key", "https://images.example/test.png", 4, 3, "date")
    with closing(open_profiles(tmp_path / "db")) as db, db:
        db.execute("INSERT INTO inspected_posts VALUES ('scope','17','date','in_range',1)")
        db.execute(
            """INSERT INTO search_body_images VALUES
            ('scope','17','key',?,1,?,4,3,'time','chrome','header_name','photo.png.png')""",
            (POST, target[3]),
        )
        db.execute(
            "INSERT INTO saved_response_files VALUES "
            "('scope','17','key','chrome',1,'revision-digest/photo.png.png','digest')"
        )

        def observed():
            return recorded_save.may_hide_saved_extension(
                db, "chrome", "v", target, 1, "image/png", "photo.png", "digest"
            )

        assert observed()
        table, clause = {
            "post": ("search_body_images", "post='18'"),
            "post_url": ("search_body_images", "post_url='other'"),
            "stable_key": ("search_body_images", "stable_key='alias'"),
            "source": ("search_body_images", "display_url='other'"),
            "order": ("search_body_images", "body_order=2"),
            "width": ("search_body_images", "width=5"),
            "height": ("search_body_images", "height=6"),
            "published": ("inspected_posts", "published='later'"),
            "browser": ("search_body_images", "browser='edge'"),
            "digest": ("saved_response_files", "sha256='other'"),
            "path": ("saved_response_files", "relative_path='revision-other/photo.png.png'"),
            "header": ("search_body_images", "response_status='no_usable_name'"),
            "decision": ("inspected_posts", "decision='out_of_range'"),
            "case": ("search_body_images", "header_name='Photo.png.png'"),
        }[change]
        db.execute(f"UPDATE {table} SET {clause}")
        if change == "case":
            db.execute("UPDATE saved_response_files SET relative_path='Photo.png.png'")
        if change == "digest":
            db.execute("UPDATE saved_response_files SET relative_path='photo.png.png'")
        assert not observed()
