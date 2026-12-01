"""Follow verified search links and persist dated-search progress between turns."""

import json
from datetime import UTC, datetime, timedelta

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import (
    _pending_count,
    _queue_rows,
    _read_list,
    collect_backlog,
    start_search,
)
from image_monitor.list_links import build_list_url
from image_monitor.paths import SEOUL
from image_monitor.search_gap import OPEN_GAPS

PAGE_LIMIT = 3
ROUTE_RECHECK_INTERVAL = timedelta(hours=1)


def period_recheck_kst(db, scope, now):
    row = db.execute(
        "SELECT json_extract(boundary, '$.recheck_after_utc')"
        " FROM period_scan_progress WHERE scope=?",
        (scope,),
    ).fetchone()
    if row and row[0]:
        due = datetime.fromisoformat(row[0])
        if now < due:
            return due.astimezone(SEOUL).isoformat()
    return None


def _next_page(listing, previous_windows):
    # inspect_list supplies canonical links from this exact gallery, query and filters.
    position = listing["search_pos"]
    links = listing["pagination_candidates"]
    excluded = listing["counts"]["pagination_excluded"]
    if listing.get("period_navigation", {}).get("source") == "gallery_empty" and (
        listing["status"] != "empty"
        or excluded
        or any(link["page"] != 1 or link["search_pos"] == position for link in links)
    ):
        return None
    later = [
        link for link in links if link["search_pos"] == position and link["page"] > listing["page"]
    ]
    if later:
        adjacent = [link for link in later if link["page"] == listing["page"] + 1]
        return adjacent[0] if len(adjacent) == 1 else None
    # Ignore an unlabelled cursor, a link back to a previous window, or a jump
    # over an adjacent link whose identity could not be validated.
    if set(excluded) - {"current_document", "duplicate"}:
        return None
    forward = [
        link
        for link in links
        if link.get("label_kind") == "next_search"
        and link["page"] == 1
        and link["search_pos"] is not None
        and link["search_pos"] != position
        and link["search_pos"] not in previous_windows
    ]
    return forward[0] if len(forward) == 1 else None


def scan_date_pages(
    db, profile, page, panel, bounds, now, *, page_limit, head=None, latest_due=None
):
    """Queue dated rows. A supplied current head is already counted by the monitor."""
    scope = profile.identity()
    result = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        stage="period_list",
        status="waiting",
        list_pages=0,
        detail_pages=0,
        saved_files=0,
        visited_pages=[],
        empty_pages=0,
        new_candidates=0,
        in_range=0,
        outside=0,
        unknown=0,
        pending_candidates=_pending_count(db, scope),
    )
    if due := period_recheck_kst(db, scope, now()):
        return result | {"status": "period_unconfirmed", "history_recheck_kst": due}
    saved = db.execute(
        "SELECT page,search_pos,boundary,previous_windows FROM period_scan_progress WHERE scope=?",
        (scope,),
    ).fetchone()
    url = profile.url()
    previous_windows = []
    anchor = None
    if saved:
        number, position, boundary_json, history = saved
        checkpoint = json.loads(boundary_json)
        if isinstance(checkpoint, dict) and "recheck_after_utc" in checkpoint:
            # On expiry retrace the whole route. Intermediate windows may have changed.
            result["rechecking_from_head"] = True
        elif isinstance(checkpoint, dict) and "scoped_boundary" in checkpoint:
            url = build_list_url(
                profile.kind,
                profile.gallery,
                profile.keyword,
                number,
                position,
                search_type=profile.search,
            )
            anchor = checkpoint["scoped_boundary"]
            previous_windows = json.loads(history)
        else:
            # Older versions could have arrived here via another widget's links.
            result["restarted_legacy_checkpoint"] = True

    for index in range(page_limit):
        if panel.stopped():
            return result | {"status": "cancelled"}
        if head is not None and url == head["url"]:
            listing = head
        else:
            if latest_due is not None:
                due = db.execute(
                    "SELECT value FROM preferences WHERE key='next_request'"
                ).fetchone()
                if now() >= latest_due or (due and datetime.fromisoformat(due[0]) >= latest_due):
                    result["status"] = "period_page_limit"
                    break
            label = "과거" if profile.mode == "since" else "지정 기간"
            panel.update(f"{label} 목록 {index + 1}/{page_limit}쪽 확인 중")
            listing = _read_list(db, profile, page, url, result, now, panel.wait, panel.stopped)
            if listing is None:
                return result
            result["list_pages"] += 1
        head = None
        number, position = listing["page"], listing["search_pos"]
        result["visited_pages"].append({"window": len(previous_windows) + 1, "page": number})
        if (
            listing["status"] not in {"observed", "empty"}
            or listing["counts"]["list_containers"] != 1
        ):
            return result | {"status": "list_requires_review"}
        if not listing["rows_complete"]:
            return result | {"status": "partial_page"}
        if listing["status"] == "empty":
            result["empty_pages"] += 1
        rows = listing["rows"]
        successor = _next_page(listing, previous_windows)
        next_url = successor["canonical_url"] if successor else None
        boundary = sorted(row["post_id"] for row in rows)
        # Empty search windows may have a visible next-search link. On replay,
        # require both the explicit empty marker and the same observed route.
        if listing["status"] == "empty" and successor:
            boundary = {"empty_next": next_url}
        counts = dict(in_range=0, outside=0, unknown=0, new_candidates=0, before_start=0)
        _queue_rows(db, scope, rows, bounds, now().isoformat(), counts)
        rejected = listing["counts"]["pagination_excluded"]
        result["last_page_evidence"] = {
            "navigation": listing["period_navigation"],
            "rows": len(rows),
            "before_start": counts.pop("before_start"),
            "rejected_links": sum(
                n for key, n in rejected.items() if key not in {"current_document", "duplicate"}
            ),
        }
        for key, count in counts.items():
            result[key] = result.get(key, 0) + count
        result["pending_candidates"] = _pending_count(db, scope)
        if anchor is not None:
            # An identical set of matching posts can acquire a different search cursor.
            # Checkpoints from alpha.103/104 only recorded that route for empty pages.
            if boundary != anchor or checkpoint.get("next_url", next_url) != next_url:
                # A changed page can skip unseen results. Replay from page one
                # next time; already queued or inspected posts remain deduplicated.
                with db:
                    db.execute("DELETE FROM period_scan_progress WHERE scope=?", (scope,))
                return result | {"status": "period_restart"}
            result["resumed"] = True
            anchor = None
        progress = {"scoped_boundary": boundary, "next_url": next_url}
        links = listing["pagination_candidates"]
        # Only defer a route that we followed into an explicitly empty window whose
        # sole visible control returns to the preceding window of this exact search.
        if (
            listing["status"] == "empty"
            and listing["period_navigation"].get("previous_search_only")
            and not rejected
            and len(links) == 1
            and links[0]["page"] == 1
            and previous_windows
            and links[0]["search_pos"] == previous_windows[-1]
        ):
            observed = now().astimezone(UTC)
            due = observed
            if bounds[1] <= observed:
                due += ROUTE_RECHECK_INTERVAL
                result["history_recheck_kst"] = due.astimezone(SEOUL).isoformat()
            else:
                # An open fixed period can acquire fresh matches before the next manual run.
                result["open_period_recheck"] = True
            progress["recheck_after_utc"] = due.isoformat()
        elif not boundary:
            result["status"] = "period_unconfirmed"
            break
        # Queue commits precede this checkpoint. A crash between them replays
        # the same page without advancing beyond any uncommitted candidates.
        with db:
            db.execute(
                "INSERT OR REPLACE INTO period_scan_progress"
                "(scope,page,search_pos,boundary,previous_windows) VALUES(?,?,?,?,?)",
                (
                    scope,
                    number,
                    position,
                    json.dumps(progress),
                    json.dumps(previous_windows),
                ),
            )
        if successor is None:
            result["status"] = "period_unconfirmed"
            break
        if successor["search_pos"] != position:
            previous_windows.append(position)
        url = next_url
    else:
        result["status"] = "period_page_limit"

    return result


def scan_period(db, profile, page, root, accepted_at, panel, *, now=lambda: datetime.now(UTC)):
    if profile.mode != "period":
        raise ValueError("지정 기간을 선택하세요.")
    scope = profile.identity()
    bounds = profile.bounds(start_search(db, profile, accepted_at))
    result = scan_date_pages(db, profile, page, panel, bounds, now, page_limit=PAGE_LIMIT)
    if result["status"] not in {"period_page_limit", "period_unconfirmed"}:
        return result
    if panel.stopped():
        return result | {"status": "cancelled"}
    collection = collect_backlog(db, profile, page, root, panel, now=now)
    result.update(
        scan_status=result["status"],
        collection=collection,
        remaining_gaps=db.execute("SELECT count(*) " + OPEN_GAPS, (scope,)).fetchone()[0],
        pending_candidates=collection["pending_candidates"],
        saved_files=collection["saved_files"],
        detail_pages=collection["detail_pages"],
    )
    if collection["status"] not in {"queue_empty", "page_checked", "queue_deferred"}:
        result["status"] = collection["status"]
    if "next_request_kst" in collection:
        result["next_request_kst"] = collection["next_request_kst"]
    return result
