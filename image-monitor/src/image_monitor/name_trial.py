"""Compare independent filename candidates with the owned browser's real Save As dialog."""

import json
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, unquote, urldefrag, urlsplit

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import INTERVAL, set_due, visit
from image_monitor.dcinside import _shared_no_identity, inspect_post, validate_post_url
from image_monitor.image_responses import observe_image_responses, usable_name
from image_monitor.native_body import _SUPPORTED_SUFFIXES, read_body_image_name
from image_monitor.native_probe import (
    close_probe_browser,
    connect_owned_browser,
    wait_for_debug_port,
)
from image_monitor.native_state import PendingSave, shared_state_path
from image_monitor.native_ui import NativeSaveLock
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
    if suffix and _shared_no_identity(source, body=True):
        token = dict(parse_qsl(urlsplit(source).query))["no"]
        consider(
            "image_query_no",
            token if PurePosixPath(token).suffix.lower() in IMAGE_SUFFIXES else token + suffix,
        )
    return names


def compare_names(suggested, candidates):
    if not candidates:
        return "no_candidate", []
    visible_suffix = PurePosixPath(suggested).suffix.lower() in IMAGE_SUFFIXES
    matches = [
        method
        for method, name in candidates.items()
        if (
            PurePosixPath(name).stem
            if not visible_suffix and PurePosixPath(name).suffix.lower() in IMAGE_SUFFIXES
            else name
        )
        == suggested
    ]
    if not matches:
        return "different", []
    return ("full_match" if visible_suffix else "stem_match"), matches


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
                ui = runtime.bind(process, title)
                ui.wait_for_initial_foreground()
                return ui

            yield page, bind
        finally:
            if owned is not None:
                close_probe_browser(owned, process)
            elif process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


def run_name_trial(
    db, profile, driver, work_root, *, now=lambda: datetime.now(UTC), sleep=time.sleep
):
    result = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        status="waiting",
        stage="reference_lookup",
        saved_files=0,
        detail_pages=0,
        list_pages=0,
    )
    scope = profile.identity()
    target = db.execute(
        """SELECT i.post,i.post_url,i.stable_key,i.display_url,i.width,i.height,p.published
           FROM search_body_images i JOIN inspected_posts p USING(scope,post)
           WHERE i.scope=? AND i.browser=? AND p.decision='in_range' AND NOT EXISTS (
             SELECT 1 FROM image_name_checks n WHERE n.scope=i.scope AND n.post=i.post
             AND n.stable_key=i.stable_key AND n.browser=i.browser)
           ORDER BY i.observed DESC,i.body_order,i.post LIMIT 1""",
        (scope, profile.browser),
    ).fetchone()
    if target is None:
        return result | {"status": "no_recorded_image"}
    post_id, url, key, source, width, height, stamp = target
    identity = validate_post_url(url)
    if (
        identity["gallery_type"],
        identity["gallery_id"],
        identity["post_id"],
        identity["canonical_url"],
    ) != (profile.kind, profile.gallery, post_id, url):
        return result | {"status": "reference_changed"}
    try:
        result["stage"] = "browser_launch"
        with reference_browser(driver, work_root, profile.browser) as (page, bind):
            result["stage"] = "post"
            with observe_image_responses(page) as responses:
                if not visit(db, result, page, url, now=now, sleep=sleep, wait_for_slot=True):
                    return result
                result["detail_pages"] = 1
                try:
                    result["stage"] = "window_binding"
                    ui = bind()
                    result["stage"] = "image_inspection"
                    post = inspect_post(
                        page,
                        expected_url=url,
                        observed_at=now(),
                        before_interaction=ui.assert_target_ready,
                    )
                    images = [
                        img
                        for img in post["images"]
                        if img["stable_key"] == key
                        and (img["display_url"], img["natural_width"], img["natural_height"])
                        == (source, width, height)
                    ]
                    if post["published_at"] != stamp or len(images) != 1:
                        return result | {"status": "reference_changed"}
                    response = responses.get(urldefrag(source).url)
                    result["image_response"] = response.status if response else "response_not_seen"
                    candidates = filename_candidates(source, response)
                    header = {k: post[k] for k in ("title", "nickname", "published_at_raw")}
                    result["stage"] = "native_dialog"
                    suggested = read_body_image_name(
                        page, ui, post_url=url, image=images[0] | {"expected_header": header}
                    )
                finally:
                    set_due(db, result, now() + INTERVAL)
            result["stage"] = "browser_close"
        result["stage"] = "record_comparison"
        extension = ui.browser_suggested_extension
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
        if result["stage"] == "native_dialog":
            result["native_stage"] = ui.stage
        return result | {"status": "name_trial_failed", "error_type": type(error).__name__}
