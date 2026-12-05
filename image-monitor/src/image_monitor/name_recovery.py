"""Recover held images from recorded posts using the native Save As filename."""

import hashlib
import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import Error as BrowserError

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import ArtifactError, _plain_path
from image_monitor.configured_search import INTERVAL, set_due, visit
from image_monitor.dcinside import RAW_JS, parse_snapshot, validate_post_url
from image_monitor.image_responses import (
    BodyImageServerWait,
    check_body_server_wait,
    direct_image_mime,
    observe_image_responses,
)
from image_monitor.name_trial import measure_name, reference_browser
from image_monitor.native_ui import NativeDesktopUnavailable, NativeFocusError, NativeUIError
from image_monitor.recorded_save import (
    MAX_BYTES,
    displayed_responses,
    file_write_status,
    image_folder,
    may_hide_saved_extension,
    publish_response,
    record_native_name,
    recorded_filename,
    usable_native_stem,
)
from image_monitor.validation import VerificationAccessDenied, VerificationError, verify_image

PENDING = """FROM image_collection_results c
    JOIN search_body_images i USING(scope,post,stable_key,browser)
    JOIN inspected_posts p USING(scope,post)
    WHERE c.scope=? AND c.browser=? AND p.decision='in_range'
      AND c.outcome IN ('name_unresolved','name_format_mismatch')"""


def _body_snapshot(page, url, now):
    """Read body positions and exclusion evidence before native UI binding or scrolling."""
    if validate_post_url(page.url)["canonical_url"] != url:
        return {}
    raw = page.locator(".write_div").evaluate(RAW_JS, timeout=15000)
    if validate_post_url(page.url)["canonical_url"] != url:
        return {}
    return parse_snapshot(raw, expected_url=url, observed_at=now())


def _excluded_references(post):
    # No decode was requested. Regular occurrences are pending in this snapshot.
    regular_orders = {}
    for image in post.get("pending_images", ()):
        regular_orders.setdefault(image["display_url"], image["body_order"])
    return {
        (post["published_at"], image["body_order"], image["display_url"]): (
            image["reason"],
            regular_orders.get(image["display_url"]),
        )
        for image in post.get("excluded_images", ())
        if post["published_at"] and image["display_url"]
    }


def _native_save_path(db, slot, target, order, browser, name, digest, direct):
    """Choose a path for the measured name, keeping an attested base file intact."""
    revision = f"revision-{digest}"
    relative = f"{revision}/{name}"
    revision_dir = _plain_path(slot / revision)
    if _plain_path(revision_dir / name).exists():
        return relative
    if not direct:
        return relative if revision_dir.is_dir() else name
    post, url, key, source, _, _, published = target
    rows = db.execute(
        """SELECT f.sha256 FROM search_body_images i
           JOIN saved_response_files f USING(scope,post,stable_key,browser,body_order)
           JOIN inspected_posts p USING(scope,post)
           WHERE i.post=:post AND i.post_url=:url AND i.stable_key=:key AND i.browser=:browser
             AND i.display_url=:source AND i.body_order=:order AND p.published=:published
             AND p.decision='in_range' AND f.relative_path=:name
           UNION SELECT sha256 FROM legacy_native_base_files
           WHERE post_url=:url AND stable_key=:key AND browser=:browser AND source=:source
             AND body_order=:order AND published=:published AND filename=:name""",
        dict(
            post=post,
            url=url,
            key=key,
            source=source,
            order=order,
            browser=browser,
            published=published,
            name=name,
        ),
    ).fetchall()
    base = _plain_path(slot / name)
    if not rows:
        # A fresh dialog may suggest a second name for an existing revision.
        return relative if revision_dir.is_dir() and not base.exists() else name
    if rows == [(digest,)]:
        return name
    if len(rows) != 1:
        return None
    if not base.is_file() or not any(entry.name == name for entry in slot.iterdir()):
        return None
    try:
        previous = verify_image(base, writer_finished=True, max_bytes=MAX_BYTES)
    except VerificationAccessDenied:
        raise
    except VerificationError:
        return None
    return relative if previous.sha256 == rows[0][0] else None


def _recover_image(db, page, ui, target, order, responses, waits, read, result, profile, root, now):
    post, url, key, source, width, height, published = target
    if type(order) is not int or order < 1:
        return "reference_changed", None, None
    try:
        measurement = measure_name(
            page, ui, target, responses, result, now, expected_order=order, waits=waits
        )
    except NativeUIError as error:
        result.update(
            native_stage=ui.stage,
            native_stop_post=post,
            native_stop_image_order=order,
            native_error=str(error)[:240],
        )
        if error.__cause__ is not None:
            result["native_cause_type"] = type(error.__cause__).__name__
        raise
    if measurement is None:
        return "reference_changed", None, None
    suggested = measurement[0]
    name = recorded_filename(suggested, ui.browser_suggested_extension)
    if not name and not (usable_native_stem(suggested) and direct_image_mime(source, responses)):
        return "name_unresolved", None, None
    result["stage"] = "image_response"
    try:
        payload = read(source)
    except BrowserError:
        payload = None
    if payload is None:
        return "body_response_unavailable" if name else "name_unresolved", None, None
    mime = direct_image_mime(source, responses) if payload[1] is None else None
    digest = hashlib.sha256(payload[0]).hexdigest()
    hidden_suffix = (
        mime
        and name == suggested
        and may_hide_saved_extension(
            db,
            profile.browser,
            page.context.browser.version,
            target,
            order,
            mime,
            suggested,
            digest,
        )
    )
    if not name or hidden_suffix:
        if mime:
            # This identifies the displayed response, even if the held search saw older bytes.
            # A partial name has no saved path and cannot complete a hold.
            with db:
                conflict = record_native_name(
                    db,
                    profile.browser,
                    page.context.browser.version,
                    target,
                    order,
                    mime,
                    suggested,
                    digest,
                    stem_only=True,
                )
            result["observed_recovery_stems"] = result.get("observed_recovery_stems", 0) + 1
            if hidden_suffix:
                result["possible_hidden_suffixes"] = result.get("possible_hidden_suffixes", 0) + 1
            if conflict:
                result["conflicting_recovery_stems"] = (
                    result.get("conflicting_recovery_stems", 0) + 1
                )
        return "name_unresolved", None, None
    result["stage"] = "verify_and_save"
    try:
        save_root = root / "saved-images"
        folder = image_folder(profile, post, order)
        relative = _native_save_path(
            db, save_root / folder, target, order, profile.browser, name, digest, mime
        )
        if relative is None:
            return "save_name_conflict", None, None
        outcome = publish_response(
            save_root, folder / Path(relative).parent, name, payload[0], width, height, result
        )
    except VerificationAccessDenied:
        return "file_read_denied", None, None
    except VerificationError:
        return "invalid_image_bytes", None, None
    except OSError as error:
        return file_write_status(error), None, None
    except ArtifactError:
        return "file_write_failed", None, None
    if outcome not in {"body_saved", "already_saved"}:
        return outcome, None, None
    proof = (page.context.browser.version, mime, name) if mime else None
    return outcome, (relative, digest), proof


def _next_targets(db, scope, seen):
    placeholders = ",".join("?" for _ in seen)
    omit_seen = f" AND i.post NOT IN ({placeholders})" if seen else ""
    selected = db.execute(
        "SELECT i.post,i.post_url "
        + PENDING
        + omit_seen
        + """
        GROUP BY i.post,i.post_url ORDER BY
            (i.post IS (SELECT post FROM name_recovery_probes WHERE scope=? AND browser=?)) DESC,
            COALESCE((SELECT v.attempted FROM name_recovery_visits v WHERE v.scope=i.scope
             AND v.browser=i.browser AND v.post=i.post),''),
            MAX(i.observed) DESC,i.post LIMIT 1""",
        (*scope, *seen, *scope),
    ).fetchone()
    if selected is None:
        return []
    post_id, url = selected
    return db.execute(
        "SELECT i.post,i.post_url,i.stable_key,i.display_url,i.width,i.height,"
        "p.published,i.body_order "
        + PENDING
        + " AND i.post=? AND i.post_url=? ORDER BY i.body_order",
        (*scope, post_id, url),
    ).fetchall()


def _record_probe(db, scope, post, resume_first):
    if resume_first:
        db.execute("INSERT OR REPLACE INTO name_recovery_probes VALUES (?,?,?)", (*scope, post))
    else:
        db.execute(
            "DELETE FROM name_recovery_probes WHERE scope=? AND browser=? AND post=?",
            (*scope, post),
        )


def _finish_hold(db, scope, target, order, current_order, outcome, record, proof=None):
    post_id, url, key, source, width, height, published = target
    with db:
        if current_order is not None and current_order != order:
            db.execute(
                """UPDATE search_body_images SET body_order=?
                   WHERE scope=? AND browser=? AND post=? AND stable_key=?""",
                (current_order, *scope, post_id, key),
            )
        db.execute(
            """UPDATE image_collection_results SET outcome=?
               WHERE scope=? AND browser=? AND post=? AND stable_key=?""",
            (outcome, *scope, post_id, key),
        )
        shareable = current_order == order
        if proof is not None:
            version, mime, name = proof
            ambiguous = record_native_name(
                db,
                scope[1],
                version,
                target,
                current_order,
                mime,
                name,
                record[1],
                relative=record[0],
            )
            shareable = shareable and not ambiguous
        elif outcome in {"body_saved", "already_saved"}:
            db.execute(
                "DELETE FROM native_saved_files WHERE browser=? AND post_url=? AND stable_key=?",
                (scope[1], url, key),
            )
        if record is None:
            return 0
        scopes = [scope[0]]
        if shareable:
            # Only share the exact file with held discoveries of the same occurrence.
            linked = db.execute(
                """UPDATE image_collection_results SET outcome='already_saved'
                   WHERE outcome IN ('name_unresolved','name_format_mismatch')
                   AND (held_sha256=? OR (held_sha256 IS NULL AND ?))
                   AND (scope,post,stable_key,browser) IN (
                       SELECT i.scope,i.post,i.stable_key,i.browser
                       FROM search_body_images i JOIN inspected_posts p USING(scope,post)
                       WHERE i.post=? AND i.stable_key=? AND i.browser=? AND i.scope<>?
                         AND i.post_url=? AND i.display_url=? AND i.body_order=?
                         AND i.width=? AND i.height=? AND p.published=? AND p.decision='in_range'
                   ) RETURNING scope""",
                # Pre-versioning holds did not record a response digest. Preserve their
                # original base-file behavior, but never infer which revision they saw.
                (
                    record[1],
                    "/" not in record[0],
                    post_id,
                    key,
                    scope[1],
                    scope[0],
                    url,
                    source,
                    order,
                    width,
                    height,
                    published,
                ),
            )
            scopes.extend(found_scope for (found_scope,) in linked)
        db.executemany(
            """INSERT OR REPLACE INTO saved_response_files
               (scope,post,stable_key,browser,body_order,relative_path,sha256)
               VALUES(?,?,?,?,?,?,?)""",
            [
                (found_scope, post_id, key, scope[1], current_order, *record)
                for found_scope in scopes
            ],
        )
        return len(scopes) - 1


def _recover_post(db, profile, page, bind, root, scope, targets, result, now, sleep):
    post_id, url = targets[0][:2]
    counts = result["recovery_counts"]
    result["selected_images"] += len(targets)
    identity = validate_post_url(url)
    if (
        identity["gallery_type"],
        identity["gallery_id"],
        identity["post_id"],
        identity["canonical_url"],
    ) != (profile.kind, profile.gallery, post_id, url):
        return "reference_changed"
    result.update(stage="post", status="waiting")
    result.pop("missing_response_target", None)
    waits = {}
    with (
        displayed_responses(page) as read,
        observe_image_responses(page, waits=waits, now=now) as responses,
    ):
        ok = visit(
            db,
            result,
            page,
            url,
            now=now,
            sleep=sleep,
            wait_for_slot=True,
            identify_missing=True,
            on_server_wait=lambda: _record_probe(db, scope, post_id, True),
        )
        missing = result.get("missing_response_target") == "same_post"
        if result["status"] != "waiting" or ok:
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO name_recovery_visits VALUES (?,?,?,?)",
                    (*scope, post_id, now().isoformat()),
                )
                # Remember the current post before publishing any file. A crash can
                # leave a verified file on disk before its SQLite receipt commits.
                if result["status"] != "server_wait":
                    _record_probe(db, scope, post_id, ok)
                if missing:
                    changed = db.executemany(
                        """UPDATE image_collection_results SET outcome='post_unavailable'
                           WHERE scope=? AND browser=? AND post=? AND stable_key=?
                           AND outcome IN ('name_unresolved','name_format_mismatch')""",
                        [(*scope, post_id, row[2]) for row in targets],
                    ).rowcount
                    result["remaining_name_holds"] -= changed
                    result["unavailable_posts"] += 1
                    counts["post_unavailable"] = counts.get("post_unavailable", 0) + changed
        if not ok:
            return "recovery_post_unavailable" if missing else result["status"]
        result["detail_pages"] += 1
        server_deadline = None
        try:
            result["stage"] = "image_inspection"
            post = _body_snapshot(page, url, now)
            exclusions = _excluded_references(post)
            ui = None
            for index, (*target, order) in enumerate(targets):
                check_body_server_wait(post, waits)
                # If the same source also appears as a regular photo, revalidate
                # that occurrence before saving it with the normal filename rules.
                reason, current_order = exclusions.get((target[6], order, target[3]), (None, order))
                record = proof = None
                try:
                    if reason and current_order is None:
                        # Preserve the outcome already recorded for post link cards in older DBs.
                        outcome = (
                            "excluded_link_preview"
                            if reason == "post_link_preview"
                            else f"excluded_{reason}"
                        )
                    else:
                        if ui is None:
                            ui = bind()
                        outcome, record, proof = _recover_image(
                            db,
                            page,
                            ui,
                            target,
                            current_order,
                            responses,
                            waits,
                            read,
                            result,
                            profile,
                            root,
                            now,
                        )
                    if outcome in {"body_saved", "already_saved"} or outcome.startswith(
                        "excluded_"
                    ):
                        linked = _finish_hold(
                            db, scope, target, order, current_order, outcome, record, proof
                        )
                        result["remaining_name_holds"] -= 1
                        result["linked_name_holds"] += linked
                        if record and "/" in record[0]:
                            result["revision_files"] = result.get("revision_files", 0) + 1
                except (NativeDesktopUnavailable, NativeFocusError) as error:
                    if isinstance(error, NativeDesktopUnavailable):
                        result["focus_stop_reason"] = "desktop_unavailable"
                    elif result.get("focus_resume") == "timed_out":
                        result["focus_stop_reason"] = "resume_timeout"
                    result["focus_stop_post"] = post_id
                    result["focus_stop_image_order"] = current_order or order
                    result["focus_unattempted_images"] = len(targets) - index - 1
                    return "recovery_focus_interrupted"
                except sqlite3.Error as error:
                    if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
                        raise
                    result["storage_checkpoint_error"] = "SQLITE_FULL"
                    outcome = "disk_full"
                counts[outcome] = counts.get(outcome, 0) + 1
                if outcome in {
                    "disk_full",
                    "file_write_failed",
                    "file_read_denied",
                    "staged_file_mismatch",
                }:
                    result["storage_stop_post"] = post_id
                    result["storage_stop_image_order"] = current_order or order
                    result["storage_unattempted_images"] = len(targets) - index - 1
                    return outcome
            check_body_server_wait(post, waits)
        except BodyImageServerWait as wait:
            server_deadline = wait.deadline
            result["image_http_status"] = wait.status
            return "server_wait"
        finally:
            try:
                minimum = now() + INTERVAL
                keep_post = (
                    server_deadline is not None
                    or result.get("storage_stop_post") == post_id
                    or result.get("focus_stop_post") == post_id
                )
                set_due(
                    db,
                    result,
                    max(minimum, server_deadline or minimum),
                    checkpoint=None
                    if keep_post
                    else lambda: _record_probe(db, scope, post_id, False),
                )
            except sqlite3.Error as error:
                if not counts.get("disk_full"):
                    raise
                result["storage_cooldown_error"] = (
                    getattr(error, "sqlite_errorname", None) or type(error).__name__
                )
    return "recovery_checked"


def recover_names(
    db, profile, driver, root, *, batch=False, now=lambda: datetime.now(UTC), sleep=time.sleep
):
    scope = (profile.identity(), profile.browser)
    pending = db.execute("SELECT count(*) " + PENDING, scope).fetchone()[0]
    base = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        status="waiting",
        stage="reference_lookup",
        saved_files=0,
        list_pages=0,
        detail_pages=0,
        selected_images=0,
        linked_name_holds=0,
        unavailable_posts=0,
    )
    result = dict(base, remaining_name_holds=pending, recovery_counts={})
    if not pending:
        return result | {"status": "no_deferred_names"}
    turns = {}
    try:
        result["stage"] = "browser_launch"
        with reference_browser(driver, root, profile.browser) as (page, bind):
            for _ in range(3 if batch else 2):
                targets = _next_targets(db, scope, turns)
                if not targets:
                    break
                result = dict(
                    base, remaining_name_holds=result["remaining_name_holds"], recovery_counts={}
                )
                turns[targets[0][0]] = result
                status = _recover_post(
                    db, profile, page, bind, root, scope, targets, result, now, sleep
                )
                result["status"] = status
                if status not in {"recovery_checked", "recovery_post_unavailable"}:
                    break
                result["stage"] = "complete"
                if not result["remaining_name_holds"] or (
                    not batch and status == "recovery_checked"
                ):
                    break
    except sqlite3.Error as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            result.update(status="disk_full", storage_checkpoint_error="SQLITE_FULL")
        else:
            result.update(status="recovery_failed", error_type=type(error).__name__)
    except Exception as error:
        result.update(status="recovery_failed", error_type=type(error).__name__)

    if not turns:
        return result
    summary = result.copy()
    if batch:
        summary["batch_posts"] = [
            {
                "post": post,
                "status": turn["status"],
                "saved_files": turn["saved_files"],
                "linked_name_holds": turn["linked_name_holds"],
                "recovery_counts": turn["recovery_counts"],
            }
            for post, turn in turns.items()
        ]
        if result["status"] in {"recovery_checked", "recovery_post_unavailable"}:
            summary["status"] = "recovery_batch_checked"
    counts = Counter()
    for turn in turns.values():
        counts.update(turn["recovery_counts"])
    summary["recovery_counts"] = dict(counts)
    for key in (
        "saved_files",
        "detail_pages",
        "selected_images",
        "revision_files",
        "linked_name_holds",
        "unavailable_posts",
        "focus_resumptions",
        "observed_recovery_stems",
        "possible_hidden_suffixes",
        "conflicting_recovery_stems",
    ):
        if any(key in turn for turn in turns.values()):
            summary[key] = sum(turn.get(key, 0) for turn in turns.values())
    return summary
