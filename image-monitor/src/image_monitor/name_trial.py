"""Compare independent filename candidates with the owned browser's real Save As dialog."""

import hashlib
import json
import math
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, unquote, urldefrag, urlsplit

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import INTERVAL, set_due, visit
from image_monitor.dcinside import _shared_no_identity, inspect_post, validate_post_url
from image_monitor.image_responses import (
    check_body_server_wait,
    direct_image_mime,
    observe_image_responses,
    usable_name,
)
from image_monitor.monitor_foreground import wait_for_foreground_click
from image_monitor.native_body import _SUPPORTED_SUFFIXES, read_body_image_name
from image_monitor.native_probe import (
    close_probe_browser,
    connect_owned_browser,
    wait_for_debug_port,
)
from image_monitor.native_state import PendingSave, shared_state_path
from image_monitor.native_ui import NativeFocusError, NativeSaveLock
from image_monitor.post_worker import NativeRuntime
from image_monitor.session_events import watch_session_changes

MIME_SUFFIX = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/avif": ".avif",
}
IMAGE_SUFFIXES = _SUPPORTED_SUFFIXES | set(MIME_SUFFIX.values())


def filename_candidates(source, response):
    names = {}

    def consider(method, value):
        if value and usable_name(value):
            names[method] = value

    if response:
        consider("response_header", response.name)
    suffix = MIME_SUFFIX.get(response.mime) if response else None
    urls = {"display_path": source}
    if response and response.url and response.url != source:
        urls["response_path"] = response.url
    for method, url in urls.items():
        leaf = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        if usable_name(leaf):
            path = PurePosixPath(leaf)
            if path.suffix.lower() in IMAGE_SUFFIXES:
                consider(method, leaf)
            elif suffix:
                consider(method, path.stem + suffix)
            else:
                consider(method + "_stem", path.stem)
    if _shared_no_identity(source, body=True):
        token = dict(parse_qsl(urlsplit(source).query))["no"]
        if PurePosixPath(token).suffix.lower() in IMAGE_SUFFIXES:
            consider("image_query_no", token)
        elif suffix:
            consider("image_query_no", token + suffix)
        else:
            consider("image_query_no_stem", token)
    return names


def compare_names(suggested, candidates):
    if not candidates:
        return "no_candidate", []
    native = PurePosixPath(suggested)
    visible_suffix = native.suffix.lower() in IMAGE_SUFFIXES
    exact = [
        method
        for method, name in candidates.items()
        if visible_suffix and not method.endswith("_stem") and name == suggested
    ]
    if exact:
        return "full_match", exact
    matches = []
    for method, name in candidates.items():
        if visible_suffix and not method.endswith("_stem"):
            continue
        candidate = PurePosixPath(name)
        stem = (
            candidate.stem
            if not method.endswith("_stem") and candidate.suffix.lower() in IMAGE_SUFFIXES
            else name
        )
        if stem == (native.stem if visible_suffix else suggested):
            matches.append(method)
    return ("stem_match" if matches else "different"), matches


@contextmanager
def reference_browser(driver, work_root, browser_kind, *, session_events=None):
    with NativeSaveLock():
        PendingSave(shared_state_path()).assert_clear()
        with (
            (
                watch_session_changes() if session_events is None else nullcontext(session_events)
            ) as events,
            isolated_browser(driver, work_root, browser_kind) as (page, bind),
        ):

            def bind_with_events():
                ui = bind()
                ui.session_events = events
                return ui

            yield page, bind_with_events


@contextmanager
def isolated_browser(driver, work_root, browser_kind):
    """Use a temporary system-browser profile with its normal download behavior."""
    runtime = NativeRuntime()
    with TemporaryDirectory(dir=work_root, ignore_cleanup_errors=True) as directory:
        profile_dir = Path(directory)
        process = runtime.launch(profile_dir, browser_kind)
        owned = None
        try:
            owned = connect_owned_browser(driver, wait_for_debug_port(profile_dir, process))
            context = owned.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()

            def bind():
                title = "Image Monitor " + uuid.uuid4().hex
                page.evaluate("title => {document.title = title}", title)
                return runtime.bind(process, title)

            yield page, bind
        finally:
            if owned is not None:
                close_probe_browser(owned, process)
            elif process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


def matching_recorded_image(post, key, source, width, height, stamp):
    images = [
        img
        for img in post["images"]
        if img["stable_key"] == key
        and (
            img["display_url"],
            img["natural_width"],
            img["natural_height"],
        )
        == (source, width, height)
    ]
    if post["published_at"] != stamp or len(images) != 1:
        return None
    return images[0]


def _measure(page, ui, target, responses, result, now, expected_order=None, *, waits=None):
    _, url, key, source, width, height, stamp = target
    result["stage"] = "image_inspection"
    ui.assert_target_ready()
    if not page.evaluate("document.visibilityState === 'visible' && document.hasFocus()"):
        raise NativeFocusError("Source document is not focused")
    post = inspect_post(
        page,
        expected_url=url,
        observed_at=now(),
        before_interaction=ui.assert_target_ready,
    )
    check_body_server_wait(post, waits)
    image = matching_recorded_image(post, key, source, width, height, stamp)
    if image is None or (expected_order is not None and image["body_order"] != expected_order):
        return None
    response = responses.get(urldefrag(source).url)
    result["image_response"] = response.status if response else "response_not_seen"
    result["image_http_status"] = response.http_status if response else None
    candidates = filename_candidates(source, response)
    header = {k: post[k] for k in ("title", "nickname", "published_at_raw")}
    result["stage"] = "native_dialog"
    result["candidate_methods"] = list(candidates)
    suggested = read_body_image_name(
        page,
        ui,
        post_url=url,
        image=image | {"expected_header": header},
    )
    check_body_server_wait(post, waits)
    return suggested, candidates


def _wait_for_name_focus(page, ui, bound_url, title, result):
    result.update(stage="waiting_for_focus", focus_resume="waiting")
    if "reference_attempt" in result:
        _progress("전용 브라우저에서 ‘파일명 비교 계속’을 기다립니다.")
    deadline = time.monotonic() + 120
    try:
        wait_for_foreground_click(
            page,
            ui,
            bound_url,
            title,
            should_stop=lambda: time.monotonic() >= deadline,
            notice="이 글의 이미지 저장명을 확인하려면 ",
            label="저장명 복구 계속" if "remaining_name_holds" in result else "파일명 비교 계속",
        )
    except NativeFocusError:
        result["focus_resume"] = "timed_out"
        raise
    result["focus_resume"] = "resumed"
    result["focus_resumptions"] = result.get("focus_resumptions", 0) + 1


def measure_name(page, ui, target, responses, result, now, expected_order=None, *, waits=None):
    bound_url, title = page.url, page.title()
    for attempt in range(2):
        try:
            return _measure(page, ui, target, responses, result, now, expected_order, waits=waits)
        except NativeFocusError:
            # Retry only before input to the native menu.
            pre_click = result["stage"] == "image_inspection" or ui.stage == "image_load"
            if attempt or not pre_click:
                result["focus_stop_reason"] = "lost_again" if pre_click else "native_input_started"
                raise
            _wait_for_name_focus(page, ui, bound_url, title, result)


def _reference_row(db, scope, browser, saved_file, now):
    if saved_file:
        return db.execute(
            """SELECT i.post,i.post_url,i.stable_key,i.display_url,i.width,i.height,
                      p.published,i.body_order,
                      CASE WHEN i.response_status='header_name' THEN i.header_name END,
                      CASE WHEN m.retry_after_utc > ? THEN m.retry_after_utc END AS retry_at
               FROM search_body_images i JOIN inspected_posts p USING(scope,post)
               JOIN image_collection_results c USING(scope,post,stable_key,browser)
               LEFT JOIN saved_reference_holds m USING(scope,post,browser)
               WHERE i.scope=? AND i.browser=? AND p.decision='in_range'
                 AND c.outcome IN ('body_saved','already_saved')
               ORDER BY retry_at,i.observed DESC,i.post,i.body_order,i.stable_key LIMIT 1""",
            (now().astimezone(UTC).isoformat(), scope, browser),
        ).fetchone()
    return db.execute(
        """SELECT i.post,i.post_url,i.stable_key,i.display_url,i.width,i.height,
                  p.published,NULL,NULL,NULL
           FROM search_body_images i JOIN inspected_posts p USING(scope,post)
           LEFT JOIN image_collection_results c USING(scope,post,stable_key,browser)
           WHERE i.scope=? AND i.browser=? AND p.decision='in_range'
             AND COALESCE(c.outcome,'') NOT GLOB 'excluded_*' AND NOT EXISTS (
             SELECT 1 FROM image_name_checks n WHERE n.scope=i.scope AND n.post=i.post
             AND n.stable_key=i.stable_key AND n.browser=i.browser)
           ORDER BY CASE WHEN c.outcome IN ('name_unresolved','name_format_mismatch') THEN 0
                         WHEN c.outcome IS NULL THEN 1 ELSE 2 END,
                    i.observed DESC,i.body_order,i.post LIMIT 1""",
        (scope, browser),
    ).fetchone()


def _matches_profile(url, profile, post_id):
    identity = validate_post_url(url)
    return (
        identity["gallery_type"],
        identity["gallery_id"],
        identity["post_id"],
        identity["canonical_url"],
    ) == (profile.kind, profile.gallery, post_id, url)


def _progress(message):
    print(f"[저장 파일명 대조] {message}", file=sys.stderr, flush=True)


def _wait_for_reference(page, seconds, result, now, sleep):
    from image_monitor.search_monitor import StatusPanel

    end = now() + timedelta(seconds=seconds)
    attempt = result["reference_attempt"]
    _progress(f"{attempt}/3번째 글 요청까지 {math.ceil(seconds)}초 대기")
    if seconds < 1:
        sleep(seconds)
        return
    tab = page.context.new_page()
    try:
        panel = StatusPanel(tab, activity="check_saved_name")
        tab.bring_to_front()
        skipped = len(result["missing_reference_statuses"]) + result["deleted_reference_notices"]
        lead = f"열 수 없는 글 {skipped}건을 건너뛰었습니다. " if skipped else ""
        while True:
            if panel.stopped():
                result["status"] = "cancelled"
                return
            remaining = (end - now()).total_seconds()
            if remaining <= 0:
                return
            panel.update(f"{lead}{attempt}/3번째 글을 {math.ceil(remaining)}초 뒤 자동으로 엽니다.")
            sleep(min(1, remaining))
    finally:
        if not tab.is_closed():
            tab.close()


def _inspect_reference(
    db, profile, session, target, order, recorded_header, work_root, result, now, sleep, saved_file
):
    post_id, url, _, source, _, _, _ = target
    page, bind = session
    if saved_file:
        from image_monitor.recorded_save import (
            compare_saved_file,
            displayed_responses,
            image_folder,
            may_hide_saved_extension,
            record_native_name,
            recorded_filename,
            saved_response_record,
            usable_native_stem,
        )

    result["stage"] = "post"
    collector = displayed_responses(page, source) if saved_file else nullcontext()
    with collector as read, observe_image_responses(page) as responses:
        if not visit(
            db,
            result,
            page,
            url,
            now=now,
            sleep=(lambda seconds: _wait_for_reference(page, seconds, result, now, sleep))
            if saved_file
            else sleep,
            stop_requested=(lambda: result["status"] == "cancelled") if saved_file else None,
            wait_for_slot=True,
            identify_missing=saved_file,
        ):
            return None
        result["detail_pages"] = 1
        try:
            if saved_file:
                _progress("본문 응답을 받았습니다. 우클릭 제안명을 확인합니다.")
            result["stage"] = "window_binding"
            ui = bind()
            measurement = measure_name(
                page, ui, target, responses, result, now, expected_order=order
            )
            if measurement is None:
                result["status"] = "reference_changed"
                return None
            suggested, candidates = measurement
            if saved_file:
                result["stage"] = "image_response"
                payload = read(source)
                if payload is None:
                    result["status"] = "body_response_unavailable"
                    return None
                result["stage"] = "saved_file_comparison"
                folder = work_root / "saved-images" / image_folder(profile, post_id, order)
                data, current_header = payload
                result.update(
                    compare_saved_file(
                        folder,
                        data,
                        suggested,
                        record=saved_response_record(db, profile, post_id, target[2], order),
                        recorded_header=recorded_header,
                        current_header=current_header,
                    )
                )
                mime = direct_image_mime(source, responses) if current_header is None else None
                if result["status"] == "saved_name_checked" and mime:
                    name = recorded_filename(suggested, ui.browser_suggested_extension)
                    digest = hashlib.sha256(data).hexdigest()
                    if name == suggested and (
                        result["saved_name_comparison"] == "stem_match"
                        or may_hide_saved_extension(
                            db,
                            profile.browser,
                            page.context.browser.version,
                            target,
                            order,
                            mime,
                            suggested,
                            digest,
                        )
                    ):
                        name = None
                    if name or usable_native_stem(suggested):
                        with db:
                            ambiguous = record_native_name(
                                db,
                                profile.browser,
                                page.context.browser.version,
                                target,
                                order,
                                mime,
                                name or suggested,
                                digest,
                                stem_only=name is None,
                            )
                        if ambiguous:
                            result["native_name_ambiguous"] = True
            return suggested, candidates, ui.browser_suggested_extension if not saved_file else None
        except Exception:
            if result["stage"] == "native_dialog":
                result["native_stage"] = ui.stage
            raise
        finally:
            set_due(db, result, now() + INTERVAL)


def run_name_trial(
    db,
    profile,
    driver,
    work_root,
    *,
    saved_file=False,
    now=lambda: datetime.now(UTC),
    sleep=time.sleep,
):
    base = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        status="waiting",
        stage="reference_lookup",
        saved_files=0,
        detail_pages=0,
        list_pages=0,
    )
    scope = profile.identity()

    missing = []
    result = base.copy()
    if saved_file:
        base.update(missing_reference_statuses=missing, deleted_reference_notices=0)
        _progress("대조할 저장 글을 찾습니다.")
    try:
        with ExitStack() as stack:
            session = None
            for attempt in range(1, 4 if saved_file else 2):
                result = base.copy()
                row = _reference_row(db, scope, profile.browser, saved_file, now)
                if row is None:
                    status = "no_saved_reference" if saved_file else "no_recorded_image"
                    return result | {"status": status}
                *target, order, recorded_header, retry_at = row
                if retry_at:
                    return result | {
                        "status": "saved_references_deferred",
                        "reference_retry_after_utc": retry_at,
                    }
                post_id, url, key, *_ = target
                if not _matches_profile(url, profile, post_id) or (
                    saved_file and (type(order) is not int or order < 1)
                ):
                    return result | {"status": "reference_changed"}
                if saved_file:
                    result["reference_attempt"] = attempt
                    _progress(f"{attempt}/3번째 저장 글을 확인합니다.")
                if session is None:
                    result["stage"] = "browser_launch"
                    session = stack.enter_context(
                        reference_browser(driver, work_root, profile.browser)
                    )
                measured = _inspect_reference(
                    db,
                    profile,
                    session,
                    target,
                    order,
                    recorded_header,
                    work_root,
                    result,
                    now,
                    sleep,
                    saved_file,
                )
                if (
                    saved_file
                    and result["status"] in {"http_error", "deleted_post_notice"}
                    and result.get("missing_response_target") == "same_post"
                ):
                    if result["status"] == "deleted_post_notice":
                        base["deleted_reference_notices"] += 1
                        result["deleted_reference_notices"] = base["deleted_reference_notices"]
                        reason = "삭제 안내"
                    else:
                        missing.append(result["http_status"])
                        reason = f"HTTP {result['http_status']}"
                    with db:
                        db.execute(
                            "INSERT OR REPLACE INTO saved_reference_holds VALUES (?,?,?,?)",
                            (
                                scope,
                                profile.browser,
                                post_id,
                                (now().astimezone(UTC) + timedelta(days=1)).isoformat(),
                            ),
                        )
                    _progress(f"{reason} 확인. 이 글의 대조를 24시간 보류했습니다.")
                    continue
                if measured is None:
                    return result
                suggested, candidates, extension = measured
                break
            else:
                return result | {"status": "saved_reference_limit", "stage": "complete"}
            result["stage"] = "browser_close"
        if saved_file:
            return result | {"stage": "complete"}
        result["stage"] = "record_comparison"
        outcome, matches = compare_names(suggested, candidates)
        with db:
            db.execute(
                "INSERT INTO image_name_checks VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    scope,
                    post_id,
                    key,
                    profile.browser,
                    now().isoformat(),
                    suggested,
                    extension,
                    json.dumps(candidates, ensure_ascii=False),
                    outcome,
                ),
            )
        return result | dict(
            status="name_compared",
            stage="complete",
            comparison=outcome,
            native_filter_extension=extension,
            candidate_methods=list(candidates),
            matching_methods=matches,
        )
    except Exception as error:
        return result | {"status": "name_trial_failed", "error_type": type(error).__name__}
