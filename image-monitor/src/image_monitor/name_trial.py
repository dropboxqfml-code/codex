"""Compare independent filename candidates with the owned browser's real Save As dialog."""

import json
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
from image_monitor.image_responses import observe_image_responses, usable_name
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
def reference_browser(driver, work_root, browser_kind):
    runtime = NativeRuntime()
    with (
        NativeSaveLock(),
        TemporaryDirectory(dir=work_root, ignore_cleanup_errors=True) as directory,
    ):
        PendingSave(shared_state_path()).assert_clear()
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


def _measure(page, ui, target, responses, result, now, expected_order=None):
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
    return suggested, candidates


def _wait_for_name_focus(page, ui, bound_url, title, result):
    result.update(stage="waiting_for_focus", focus_resume="waiting")
    deadline = time.monotonic() + 120
    try:
        wait_for_foreground_click(
            page,
            ui,
            bound_url,
            title,
            should_stop=lambda: time.monotonic() >= deadline,
            notice="이 글의 이미지 저장명을 확인하려면 ",
            label="파일명 비교 계속",
        )
    except NativeFocusError:
        result["focus_resume"] = "timed_out"
        raise
    result["focus_resume"] = "resumed"


def measure_name(page, ui, target, responses, result, now, expected_order=None):
    bound_url, title = page.url, page.title()
    for attempt in range(2):
        try:
            return _measure(page, ui, target, responses, result, now, expected_order)
        except NativeFocusError:
            # Retry only before input to the native menu.
            pre_click = result["stage"] == "image_inspection" or ui.stage == "image_load"
            if attempt or not pre_click:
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
             AND COALESCE(c.outcome,'') <> 'excluded_link_preview' AND NOT EXISTS (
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
            sleep=sleep,
            wait_for_slot=True,
            identify_missing=saved_file,
        ):
            return None
        result["detail_pages"] = 1
        try:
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
                        recorded_header=recorded_header,
                        current_header=current_header,
                    )
                )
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
        base["missing_reference_statuses"] = missing
    try:
        with ExitStack() as stack:
            session = None
            for _ in range(3 if saved_file else 1):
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
                    and result["status"] == "http_error"
                    and result.get("missing_response_target") == "same_post"
                ):
                    missing.append(result["http_status"])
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
