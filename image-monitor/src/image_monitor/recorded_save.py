"""Save displayed body images under observed native dialog or response filenames."""

import base64
import errno
import hashlib
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import NamedTuple
from urllib.parse import urldefrag

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import ArtifactError, _plain_path, _publish, _relative_path
from image_monitor.configured_search import INTERVAL, set_due, visit
from image_monitor.dcinside import inspect_post, validate_post_url
from image_monitor.image_responses import direct_image_mime, disposition_name, usable_name
from image_monitor.name_trial import matching_recorded_image
from image_monitor.paths import RESERVED
from image_monitor.validation import (
    EXTENSIONS,
    VerificationAccessDenied,
    VerificationContentMismatch,
    VerificationError,
    verify_image,
)

MAX_BYTES = 32 * 1024 * 1024
SUFFIX_FORMAT = {"." + suffix: fmt for fmt, suffix in EXTENSIONS.items()} | {
    ".tif": "TIFF",
    ".jpeg": "JPEG",
    ".jfif": "JPEG",
    ".jpe": "JPEG",
}


def _usable_native_text(text):
    return bool(
        text and usable_name(text) and text.partition(".")[0].rstrip().upper() not in RESERVED
    )


def usable_native_stem(text):
    # Leave room for the shortest supported image suffix in a Windows filename.
    return _usable_native_text(text) and len(text.encode("utf-16-le")) <= 502


def recorded_filename(text, extension):
    if not _usable_native_text(text):
        return None
    suffix = PureWindowsPath(text).suffix.lower()
    if not suffix and extension in {".png", ".gif", ".bmp", ".webp"}:
        text += extension
        suffix = extension
    return text if suffix in SUFFIX_FORMAT and len(text.encode("utf-16-le")) <= 510 else None


@contextmanager
def displayed_responses(page, only_source=None):
    """Index original top-frame image URLs and keep redirects tied to their request ID."""
    session = page.context.new_cdp_session(page.main_frame)
    try:
        frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        by_source = {}
        matched = set()
        completed = set()
        lengths = {}
        responses = {}
        if only_source is not None:
            only_source = urldefrag(only_source).url

        def requested(event):
            if (
                event.get("type") != "Image"
                or event.get("frameId") != frame
                or "redirectResponse" in event
            ):
                return
            source = urldefrag(event["request"]["url"]).url
            if only_source is not None and source != only_source:
                return
            if len(by_source) >= 1024 and source not in by_source:
                return
            key = event["requestId"]
            if source in by_source and by_source[source] != key:
                by_source[source] = None  # A repeated request cannot identify unique bytes.
                return
            by_source[source] = key
            matched.add(key)

        def received(event):
            key = event["requestId"]
            if key in matched and event.get("frameId") == frame and event["type"] == "Image":
                response = event["response"]
                headers = {k.lower(): v for k, v in response["headers"].items()}
                responses[key] = (
                    response["status"],
                    disposition_name(headers.get("content-disposition")),
                )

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

        def read(source):
            key = by_source.get(urldefrag(source).url)
            if key not in completed or key not in responses:
                return None
            status, header_name = responses[key]
            if status != 200 or lengths.get(key, 0) > MAX_BYTES:
                return None
            body = session.send("Network.getResponseBody", {"requestId": key}, timeout=10_000)
            if not body["base64Encoded"] or len(body["body"]) > 4 * ((MAX_BYTES + 2) // 3):
                return None
            data = base64.b64decode(body["body"], validate=True)
            if not 0 < len(data) <= MAX_BYTES:
                return None
            return data, header_name

        yield read
    finally:
        session.detach()


def _matching_saved_image(target, data, digest=None):
    if (
        not target.is_file()
        or target.stat().st_size != len(data)
        or not any(entry.name == target.name for entry in target.parent.iterdir())
    ):
        return None
    try:
        existing = verify_image(target, writer_finished=True, max_bytes=MAX_BYTES)
    except VerificationAccessDenied:
        raise
    except VerificationError:
        return None
    return existing if existing.sha256 == (digest or hashlib.sha256(data).hexdigest()) else None


def _response_mismatch(verified, name, width, height, result):
    result["detected_format"] = verified.detected_format
    if (verified.width, verified.height) != (width, height):
        return "reference_changed"
    if SUFFIX_FORMAT[PureWindowsPath(name).suffix.lower()] != verified.detected_format:
        return "name_format_mismatch"
    return None


def publish_response(root, folder, name, data, width, height, result):
    root = _plain_path(root)
    root.mkdir(exist_ok=True)
    target = _plain_path(root / folder / name)
    existing = _matching_saved_image(target, data)
    if existing is not None:
        return _response_mismatch(existing, name, width, height, result) or "already_saved"
    with TemporaryDirectory(dir=root) as temporary:
        staged = Path(temporary) / "body-image"
        if staged.write_bytes(data) != len(data):
            return "staged_file_mismatch"
        try:
            verified = verify_image(
                staged,
                writer_finished=True,
                max_bytes=MAX_BYTES,
                expected_sha256=hashlib.sha256(data).hexdigest(),
            )
        except VerificationContentMismatch:
            return "staged_file_mismatch"
        if mismatch := _response_mismatch(verified, name, width, height, result):
            return mismatch
        if _plain_path(target).exists():
            # A second collector may have published the same response during staging.
            return "already_saved" if _matching_saved_image(target, data) else "save_name_conflict"
        try:
            _publish(staged, target, verified.to_dict())
        except (ArtifactError, FileExistsError) as error:
            if isinstance(error, ArtifactError):
                if str(error) == "verification_mismatch":
                    return "staged_file_mismatch"
                if str(error) != "destination_exists":
                    raise
            return "already_saved" if _matching_saved_image(target, data) else "save_name_conflict"
        result["saved_files"] = result.get("saved_files", 0) + 1
        return "body_saved"


def image_folder(profile, post_id, order):
    return Path(f"{profile.kind}-{profile.gallery}") / f"post-{post_id}" / f"image-{order}"


def _compare_response_names(left, right):
    if not left or not right:
        return "unavailable"
    return "match" if left == right else "different"


def saved_response_record(db, profile, post, key, order):
    return db.execute(
        "SELECT relative_path,sha256 FROM saved_response_files"
        " WHERE scope=? AND post=? AND stable_key=? AND browser=? AND body_order=?",
        (profile.identity(), post, key, profile.browser, order),
    ).fetchone()


def compare_saved_file(
    folder, data, suggested, *, recorded_header=None, current_header=None, record=None
):
    """Compare the native field with the verified file for this recorded image."""
    digest = hashlib.sha256(data).hexdigest()
    try:
        if record is not None:
            relative, recorded_digest = record
            if recorded_digest != digest:
                return {"status": "saved_bytes_changed"}
            path = _relative_path(folder, relative)
            if not any(p.name == path.name for p in path.parent.iterdir()):
                return {"status": "saved_file_missing"}
        else:
            # Older and native-only records identify a folder, not a specific file.
            entries = (
                entry
                for entry in _plain_path(folder).iterdir()
                if entry.suffix.lower() in SUFFIX_FORMAT
            )
            path = next(entries, None)
            if path is None:
                return {"status": "saved_file_missing"}
            if next(entries, None) is not None:
                return {"status": "saved_file_ambiguous"}
        verified = verify_image(_plain_path(path), writer_finished=True, max_bytes=MAX_BYTES)
    except FileNotFoundError:
        return {"status": "saved_file_missing"}
    except (ArtifactError, OSError, VerificationError):
        return {"status": "saved_file_unverified"}
    if verified.sha256 != digest:
        return {"status": "saved_bytes_changed"}
    if path.name == suggested:
        comparison = "full_match"
    elif path.stem == suggested:
        comparison = "stem_match"
    else:
        comparison = "different"
    return {
        "status": "saved_name_checked",
        "saved_name_comparison": comparison,
        "response_name_comparisons": {
            "recorded_to_disk": _compare_response_names(recorded_header, path.name),
            "current_to_disk": _compare_response_names(current_header, path.name),
            "recorded_to_current": _compare_response_names(recorded_header, current_header),
        },
    }


def file_write_status(error):
    if error.errno == errno.ENOSPC or getattr(error, "winerror", None) in {39, 112}:
        return "disk_full"
    return "file_write_failed"


def _native_names_conflict(observations):
    complete_names = set()
    visible = set()
    for name, stem_only in observations:
        if stem_only:
            visible.add(name)
        else:
            complete_names.add(name)
    if len(complete_names) > 1:
        return True
    if complete_names:
        name = complete_names.pop()
        return not visible.issubset({name, PureWindowsPath(name).stem})
    if len(visible) < 2:
        return False
    # Two different field values can show the same filename with and without its suffix.
    return not any(
        recorded_filename(name, None) and visible == {name, PureWindowsPath(name).stem}
        for name in visible
    )


def _native_response_key(browser, version, target, order, mime, digest):
    post, url, key, source, width, height, published = target
    return dict(
        post=post,
        browser=browser,
        version=version,
        url=url,
        key=key,
        source=source,
        width=width,
        height=height,
        published=published,
        body_order=order,
        mime=mime,
        digest=digest,
    )


def _native_observations(db, evidence):
    return db.execute(
        """SELECT filename,stem_only FROM native_saved_files
           WHERE browser=:browser AND post_url=:url AND version=:version
             AND published=:published AND stable_key=:key AND source=:source
             AND body_order=:body_order AND width=:width AND height=:height
             AND mime=:mime AND sha256=:digest""",
        evidence,
    )


def _header_stems(db, browser, post_id, url, published, key=None):
    # A saved response header is an alternative explanation of the field text,
    # not evidence that the dialog supplied the header's complete filename.
    receipts = db.execute(
        """SELECT DISTINCT i.stable_key,i.display_url,i.body_order,i.width,i.height,
                           f.sha256,i.header_name
           FROM search_body_images i
           JOIN saved_response_files f USING(scope,post,stable_key,browser,body_order)
           JOIN inspected_posts p USING(scope,post)
           WHERE i.browser=? AND i.post=? AND i.post_url=? AND p.published=?
             AND p.decision='in_range' AND i.response_status='header_name'
             AND (? IS NULL OR i.stable_key=?)
             AND f.relative_path IN (i.header_name,
                                     'revision-' || f.sha256 || '/' || i.header_name)""",
        (browser, post_id, url, published, key, key),
    )
    return {(*identity, PureWindowsPath(leaf).stem) for *identity, leaf in receipts}


def may_hide_saved_extension(db, browser, version, target, order, mime, name, digest):
    """Check whether this field text could omit the suffix of an observed name."""
    evidence = _native_response_key(browser, version, target, order, mime, digest)
    for observed, stem_only in _native_observations(db, evidence):
        if (observed if stem_only else PureWindowsPath(observed).stem) == name:
            return True
    post_id, url, key, source, width, height, published = target
    return (key, source, order, width, height, digest, name) in _header_stems(
        db, browser, post_id, url, published, key
    )


def record_native_name(
    db, browser, version, target, order, mime, name, digest, *, relative=None, stem_only=False
):
    """Record a dialog observation and check the names known for this exact response."""
    evidence = _native_response_key(browser, version, target, order, mime, digest)
    evidence.update(
        name=name,
        relative=relative,
        comparison_only=int(relative is None),
        stem_only=int(stem_only),
    )
    # Comparing a name must never overwrite a path attested by a completed save.
    db.execute(
        """INSERT INTO native_saved_files
               (browser,version,post_url,stable_key,published,source,body_order,width,height,
                mime,filename,sha256,relative_path,comparison_only,stem_only)
               VALUES(:browser,:version,:url,:key,:published,:source,:body_order,:width,:height,
                      :mime,:name,:digest,:relative,:comparison_only,:stem_only)
               ON CONFLICT DO UPDATE SET relative_path=excluded.relative_path,
                   comparison_only=excluded.comparison_only, stem_only=excluded.stem_only
               WHERE excluded.comparison_only=0
                  OR (native_saved_files.stem_only=1 AND excluded.stem_only=0)""",
        evidence,
    )
    return _native_names_conflict(_native_observations(db, evidence))


class _NativeFile(NamedTuple):
    name: str
    relative: str | None
    stem_only: bool
    may_hide_header_suffix: bool


def native_file_candidates(db, browser, version, url, post, responses):
    rows = db.execute(
        """SELECT stable_key,source,body_order,width,height,mime,filename,sha256,
                  CASE WHEN comparison_only=0 THEN COALESCE(relative_path, filename) END, stem_only
           FROM native_saved_files WHERE browser=? AND version=? AND post_url=? AND published=?""",
        (browser, version, url, post["published_at"]),
    ).fetchall()
    if not rows:
        return {}
    stems = _header_stems(
        db,
        browser,
        post.get("post_id") or validate_post_url(url)["post_id"],
        url,
        post["published_at"],
    )
    known = {}
    for key, source, order, width, height, mime, name, digest, relative, stem_only in rows:
        versions = known.setdefault((key, source, order, width, height, mime), {})
        possible_stem = (key, source, order, width, height, digest, name) in stems
        versions.setdefault(digest, []).append(
            _NativeFile(name, relative, stem_only, possible_stem)
        )
    candidates = {}
    for image in post["images"]:
        source = image["display_url"]
        identity = (
            image["stable_key"],
            source,
            image["body_order"],
            image["natural_width"],
            image["natural_height"],
            direct_image_mime(source, responses),
        )
        if identity in known:
            candidates[image["stable_key"]] = known[identity]
    return candidates


def _verified_native_file(folder, versions, data, digest):
    matches = versions.get(digest)
    if not matches:
        return None, "response_changed"
    if _native_names_conflict((item.name, item.stem_only) for item in matches):
        return None, "native_name_ambiguous"
    complete = next((item for item in matches if not item.stem_only), None)
    if complete is None or complete.may_hide_header_suffix:
        return None, "native_extension_unconfirmed"
    name, relative = complete.name, complete.relative
    if not name or recorded_filename(name, None) != name:
        return None, "saved_file_unverified"
    if relative is None:
        return None, "native_name_without_save"
    if relative not in (name, f"revision-{digest}/{name}"):
        return None, "saved_file_unverified"
    try:
        target = _relative_path(folder, relative)
        target.stat()
        if _matching_saved_image(target, data, digest) is not None:
            return (name, relative), None
    except FileNotFoundError:
        return None, "saved_file_missing"
    except (OSError, ArtifactError):
        return None, "saved_file_unverified"
    return None, "saved_file_unverified"


def _publish_collected_file(root, folder, name, data, image, result):
    # A post edit can give a different response the same name in the same body
    # slot. Keep the original and make replays of each version deterministic.
    digest = hashlib.sha256(data).hexdigest()
    revision = Path("revision-" + digest)
    slot = _plain_path(root / folder)
    versioned = _plain_path(slot / revision / name).exists() or (
        slot.is_dir()
        and not _plain_path(slot / name).exists()
        and any(entry.suffix.lower() in SUFFIX_FORMAT for entry in slot.iterdir())
    )
    relative = revision / name if versioned else Path(name)
    dimensions = (image["natural_width"], image["natural_height"])
    status = publish_response(root, folder / relative.parent, name, data, *dimensions, result)
    if status == "save_name_conflict" and not versioned:
        relative = revision / name
        status = publish_response(root, folder / revision, name, data, *dimensions, result)
    return status, relative.as_posix(), digest


def collect_images(
    profile,
    post_id,
    images,
    read,
    root,
    result,
    *,
    native_files=None,
    file_records=None,
    held_digests=None,
    between_images=None,
):
    """Publish eligible images independently. Return the result for each inventory entry."""
    from playwright.sync_api import Error as BrowserError

    outcomes = {}
    counts = result["image_save_counts"] = {}
    for index, image in enumerate(images):
        if index and between_images is not None and not between_images():
            break
        stop_for_storage = False
        try:
            payload = read(image["display_url"])
            if payload is None:
                status = "body_response_unavailable"
            else:
                data, header = payload
                name = recorded_filename(header, None)
                order = image["body_order"]
                key = image["stable_key"]
                folder = image_folder(profile, post_id, order)
                if name is None:
                    status = "name_unresolved"
                    digest = hashlib.sha256(data).hexdigest()
                    versions = (native_files or {}).get(key)
                    if header is None and versions:
                        record, reason = _verified_native_file(
                            root / "saved-images" / folder, versions, data, digest
                        )
                        if reason:
                            holds = result.setdefault("native_reuse_hold_reasons", {})
                            holds[reason] = holds.get(reason, 0) + 1
                        else:
                            status = "already_saved"
                            name, relative = record
                            result["reused_native_files"] = result.get("reused_native_files", 0) + 1
                else:
                    publication = {}
                    status, relative, digest = _publish_collected_file(
                        root / "saved-images", folder, name, data, image, publication
                    )
                    result["saved_files"] += publication.get("saved_files", 0)
                if status in {"body_saved", "already_saved"}:
                    if file_records is not None:
                        file_records[key] = (order, relative, digest)
                    if relative != name:
                        result["revision_files"] = result.get("revision_files", 0) + 1
                elif held_digests is not None and status in {
                    "name_unresolved",
                    "name_format_mismatch",
                }:
                    held_digests[key] = digest
        except VerificationAccessDenied:
            status = "file_read_denied"
            stop_for_storage = True
        except VerificationError:
            status = "invalid_image_bytes"
        except BrowserError:
            status = "body_response_unavailable"
        except OSError as error:
            status = file_write_status(error)
            stop_for_storage = (
                status == "disk_full"
                or isinstance(error, PermissionError)
                or error.errno == errno.EROFS
                or getattr(error, "winerror", None) in {5, 19}
            )
        except ArtifactError:
            status = "file_write_failed"
        outcomes[image["stable_key"]] = status
        counts[status] = counts.get(status, 0) + 1
        if stop_for_storage or status == "staged_file_mismatch":
            result["storage_stop_image_order"] = image["body_order"]
            result["storage_unattempted_images"] = len(images) - index - 1
            break
    return outcomes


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
           LEFT JOIN image_collection_results c USING(scope,post,stable_key,browser)
           WHERE n.scope=? AND n.browser=? AND p.decision='in_range'
             AND COALESCE(c.outcome,'') NOT GLOB 'excluded_*'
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
        with displayed_responses(page, source) as read:
            if not visit(db, result, page, url, now=now, sleep=sleep, wait_for_slot=True):
                return result
            result["detail_pages"] = 1
            try:
                post = inspect_post(page, expected_url=url, observed_at=now())
                image = matching_recorded_image(post, key, source, width, height, stamp)
                if not image or image["body_order"] != order:
                    return result | {"status": "reference_changed"}
                result["stage"] = "image_response"
                payload = read(source)
                if payload is None:
                    return result | {"status": "body_response_unavailable"}
                data, header_name = payload
            finally:
                set_due(db, result, now() + INTERVAL)
        result["header_comparison"] = "no_candidate"
        if header_name:
            result["header_comparison"] = "full_match" if header_name == name else "different"
        result["stage"] = "verify_and_save"
        folder = image_folder(profile, post_id, order)
        save_root = work_root / "saved-images"
        if record := saved_response_record(db, profile, post_id, key, order):
            relative, digest = record
            if digest != hashlib.sha256(data).hexdigest():
                return result | {"status": "reference_changed"}
            if Path(relative).name == name:
                target = _relative_path(save_root / folder, relative)
                folder = target.parent.relative_to(save_root.absolute())
        status = publish_response(save_root, folder, name, data, width, height, result)
        return result | {"stage": "complete", "status": status}
    except VerificationAccessDenied:
        return result | {"status": "file_read_denied"}
    except VerificationError:
        return result | {"status": "invalid_image_bytes"}
    except Exception as error:
        return result | {"status": "recorded_save_failed", "error_type": type(error).__name__}
