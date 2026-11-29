"""Save one displayed body response under its previously observed native dialog name."""

import base64
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from urllib.parse import urldefrag

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import _plain_path, _publish
from image_monitor.configured_search import INTERVAL, set_due, visit
from image_monitor.dcinside import inspect_post, validate_post_url
from image_monitor.image_responses import disposition_name, usable_name
from image_monitor.name_trial import matching_recorded_image
from image_monitor.paths import RESERVED
from image_monitor.validation import EXTENSIONS, VerificationError, verify_image

MAX_BYTES = 32 * 1024 * 1024
SUFFIX_FORMAT = {"." + suffix: fmt for fmt, suffix in EXTENSIONS.items()} | {
    ".tif": "TIFF",
    ".jpeg": "JPEG",
    ".jfif": "JPEG",
    ".jpe": "JPEG",
}


def recorded_filename(text, extension):
    if not text or not usable_name(text) or text.partition(".")[0].rstrip().upper() in RESERVED:
        return None
    suffix = PureWindowsPath(text).suffix.lower()
    if not suffix and extension in {".png", ".gif", ".bmp", ".webp"}:
        text += extension
        suffix = extension
    return text if suffix in SUFFIX_FORMAT and len(text.encode("utf-16-le")) <= 510 else None


@contextmanager
def displayed_response(page, source):
    """Observe only a top-frame image request starting at the exact DOM source."""
    session = page.context.new_cdp_session(page.main_frame)
    try:
        frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        source = urldefrag(source).url
        matched = set()
        completed = set()
        lengths = {}
        responses = {}

        def requested(event):
            if (
                event.get("type") == "Image"
                and event.get("frameId") == frame
                and urldefrag(event["request"]["url"]).url == source
            ):
                matched.add(event["requestId"])

        def received(event):
            key = event["requestId"]
            if key in matched and event.get("frameId") == frame and event["type"] == "Image":
                responses[key] = event["response"]

        def count_bytes(event):
            key = event["requestId"]
            if key in matched:
                lengths[key] = lengths.get(key, 0) + event["dataLength"]

        def finished(event):
            key = event["requestId"]
            if key in matched:
                completed.add(key)

        session.on("Network.requestWillBeSent", requested)
        session.on("Network.responseReceived", received)
        session.on("Network.dataReceived", count_bytes)
        session.on("Network.loadingFinished", finished)
        session.send(
            "Network.enable",
            {"maxResourceBufferSize": MAX_BYTES, "maxTotalBufferSize": MAX_BYTES * 2},
        )

        def read():
            if len(matched) != 1 or matched != completed:
                return None
            key = next(iter(matched))
            response = responses.get(key)
            if not response or response["status"] != 200 or lengths.get(key, 0) > MAX_BYTES:
                return None
            body = session.send("Network.getResponseBody", {"requestId": key}, timeout=10_000)
            if not body["base64Encoded"] or len(body["body"]) > 4 * ((MAX_BYTES + 2) // 3):
                return None
            data = base64.b64decode(body["body"], validate=True)
            if not 0 < len(data) <= MAX_BYTES:
                return None
            headers = {k.lower(): v for k, v in response["headers"].items()}
            return data, disposition_name(headers.get("content-disposition"))

        yield read
    finally:
        session.detach()


def publish_response(root, folder, name, data, width, height, result):
    root = _plain_path(root)
    root.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=root) as temporary:
        staged = Path(temporary) / "body-image"
        staged.write_bytes(data)
        verified = verify_image(staged, writer_finished=True, max_bytes=MAX_BYTES)
        result["detected_format"] = verified.detected_format
        if (verified.width, verified.height) != (width, height):
            return "reference_changed"
        if SUFFIX_FORMAT[PureWindowsPath(name).suffix.lower()] != verified.detected_format:
            return "name_format_mismatch"
        target = _plain_path(root / folder / name)
        if target.exists():
            if (
                not target.is_file()
                or target.stat().st_size != verified.file_size
                or not any(entry.name == name for entry in target.parent.iterdir())
            ):
                return "save_name_conflict"
            try:
                existing = verify_image(target, writer_finished=True, max_bytes=MAX_BYTES)
            except VerificationError:
                return "save_name_conflict"
            return "already_saved" if existing.sha256 == verified.sha256 else "save_name_conflict"
        _publish(staged, target, verified.to_dict())
        result["saved_files"] = 1
        return "body_saved"


def run_recorded_save(
    db, profile, page, work_root, *, now=lambda: datetime.now(UTC), sleep=time.sleep
):
    result = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        status="waiting",
        stage="reference_lookup",
        detail_pages=0,
        list_pages=0,
        saved_files=0,
    )
    row = db.execute(
        """SELECT i.post, i.post_url, i.stable_key, i.display_url, i.width, i.height,
                  p.published, i.body_order, n.dialog_text, n.filter_extension
           FROM image_name_checks n JOIN search_body_images i USING(scope,post,stable_key,browser)
           JOIN inspected_posts p USING(scope,post)
           WHERE n.scope=? AND n.browser=? AND p.decision='in_range'
           ORDER BY n.checked DESC,i.post,i.body_order LIMIT 1""",
        (profile.identity(), profile.browser),
    ).fetchone()
    if row is None:
        return result | {"status": "no_name_reference"}
    post_id, url, key, source, width, height, stamp, order, dialog, extension = row
    identity = validate_post_url(url)
    if (
        (
            identity["gallery_type"],
            identity["gallery_id"],
            identity["post_id"],
            identity["canonical_url"],
        )
        != (profile.kind, profile.gallery, post_id, url)
        or type(order) is not int
        or order < 1
    ):
        return result | {"status": "reference_changed"}
    name = recorded_filename(dialog, extension)
    if name is None:
        return result | {"status": "name_unresolved"}
    result["stage"] = "post"
    try:
        with displayed_response(page, source) as read:
            if not visit(db, result, page, url, now=now, sleep=sleep, wait_for_slot=True):
                return result
            result["detail_pages"] = 1
            try:
                post = inspect_post(page, expected_url=url, observed_at=now())
                if not matching_recorded_image(post, key, source, width, height, stamp):
                    return result | {"status": "reference_changed"}
                result["stage"] = "image_response"
                payload = read()
                if payload is None:
                    return result | {"status": "body_response_unavailable"}
                data, header_name = payload
            finally:
                set_due(db, result, now() + INTERVAL)
        result["header_comparison"] = "no_candidate"
        if header_name:
            result["header_comparison"] = "full_match" if header_name == name else "different"
        result["stage"] = "verify_and_save"
        folder = Path(f"{profile.kind}-{profile.gallery}") / f"post-{post_id}" / f"image-{order}"
        status = publish_response(
            work_root / "saved-images", folder, name, data, width, height, result
        )
        return result | {"stage": "complete", "status": status}
    except VerificationError:
        return result | {"status": "invalid_image_bytes"}
    except Exception as error:
        return result | {"status": "recorded_save_failed", "error_type": type(error).__name__}
