"""Follow verified search links and persist dated-search progress between turns."""

import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import (
    _pending_count,
    _queue_rows,
    _read_list,
    collect_backlog,
    start_search,
    visit,
)
from image_monitor.dcinside import _published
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


def _next_page(listing, previous_windows, *, same_window_only=False):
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
    if same_window_only or set(excluded) - {"current_document", "duplicate"}:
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


def _numbered_window_ended(listing):
    if not listing["period_navigation"].get("numbered_end"):
        return False
    excluded = listing["counts"]["pagination_excluded"]
    group = listing["period_navigation"].get("number_group")
    if excluded and not (
        group and group["last"] == listing["page"] and set(excluded) == {"duplicate"}
    ):
        return False
    links = listing["pagination_candidates"]
    position, page = listing["search_pos"], listing["page"]
    if not links:
        return False
    back, forward = links[:-1], links[-1]
    previous_page = back[-1]["page"] if back else 0
    return (
        forward.get("label_kind") == "next_search"
        and forward["page"] == 1
        and forward["search_pos"] not in {position, None}
        and all(link["search_pos"] == position and link["page"] < page for link in back)
        and previous_page == page - 1
    )


def _single_page_posts(listing):
    if listing["period_navigation"].get("single_page") and listing["rows_complete"]:
        return {row["post_id"] for row in listing["rows"]}
    return set()


def _lookup_progress_key(profile, day):
    parts = ["date_position", profile.identity()]
    if day and day != profile.end:
        parts.append(day)
    return json.dumps(parts)


def _date_checkpoints(saved):
    """Unpack the current and previous positions from one compare-and-swap row."""
    if not saved:
        return None, None
    page, position, boundary, history = saved
    checkpoint = json.loads(boundary)
    if isinstance(checkpoint, dict) and (previous := checkpoint.pop("previous_position", None)):
        return (page, position, json.dumps(checkpoint), history), tuple(previous)
    return saved, None


def pending_group_end(db, profile, day):
    saved = db.execute(
        "SELECT page,search_pos,boundary,previous_windows FROM period_scan_progress WHERE scope=?",
        (_lookup_progress_key(profile, day),),
    ).fetchone()
    for route in _date_checkpoints(saved):
        if route:
            checkpoint = json.loads(route[2])
            if isinstance(checkpoint, dict) and checkpoint.get("confirm_group_end") is True:
                return [route[0] - 1, route[0]]
    return None


def _remove_checkpoint(db, key, saved, *, active_lookup=None):
    # A second scan can replace this checkpoint while an HTTP request is in flight.
    if not saved:
        return True
    sql = (
        "DELETE FROM period_scan_progress WHERE scope=? AND page=?"
        " AND search_pos IS ? AND boundary=? AND previous_windows=?"
    )
    if active_lookup:
        sql += " AND EXISTS (SELECT 1 FROM period_lookup_days WHERE scope=? AND lookup_day=?)"
    return db.execute(sql, (key, *saved, *(active_lookup or ()))).rowcount


def _advance_lookup_day(db, profile, day, reason):
    at_start = day == profile.start
    next_day = (
        profile.end if at_start else (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    )
    # Keep the current date if there are unfinished pages for it, or another run moved it.
    changed = db.execute(
        "UPDATE period_lookup_days SET lookup_day=? WHERE scope=? AND lookup_day=?"
        " AND NOT EXISTS (SELECT 1 FROM period_scan_progress WHERE scope=?)",
        (next_day, profile.identity(), day, _lookup_progress_key(profile, day)),
    )
    if changed.rowcount:
        return dict(next_lookup_date=next_day, date_round_finished=at_start, date_window_end=reason)
    return {}


def _post_times(listing):
    times = {}
    for row in listing["rows"]:
        published, _ = _published(row["published_at_raw"])
        if published is None:
            return {}
        times[row["post_id"]] = published
    return times


def advance_unlisted_day(db, profile, day, head):
    """Corroborate a no-result date reply with fully dated rows on one gallery page."""
    if not _single_page_posts(head):
        return {}
    days = {stamp[:10] for stamp in _post_times(head).values()}
    if not days:
        return {}
    if day in days or not min(days) < day < max(days):
        return {}
    with db:
        return _advance_lookup_day(db, profile, day, "unlisted_day")


def _matches_through_day(listing, head, day):
    # A dated search can omit newer posts. Require the entire visible slice, including
    # a post on the requested day, with the same publication times in both snapshots.
    landed = _post_times(listing)
    expected = {post: stamp for post, stamp in _post_times(head).items() if stamp[:10] <= day}
    return landed == expected and any(stamp[:10] == day for stamp in landed.values())


def _numbered_urls(listing):
    total = listing["period_navigation"].get("numbered_pages", 0)
    if not total or not listing["rows_complete"] or listing["counts"]["pagination_excluded"]:
        return []
    links = listing["pagination_candidates"]
    pages = list(range(1, total + 1))
    rest = [n for n in pages if n != listing["page"]]
    if [link["page"] for link in links] != rest or any(
        link["search_pos"] != listing["search_pos"] for link in links
    ):
        return []
    urls = [link["canonical_url"] for link in links]
    urls.insert(listing["page"] - 1, listing["url"])
    return urls


def _page_proof(urls, stamps):
    if not urls or not stamps:
        return None
    # Include row order, times, and every page destination in this bounded checkpoint.
    return sha256(json.dumps([urls, list(stamps.items())]).encode()).hexdigest()


def _group_record(listing):
    group = listing["period_navigation"].get("number_group")
    if group and (proof := _page_proof([listing["url"], group], _post_times(listing))):
        return dict(
            page=listing["page"],
            start=group["start"],
            last=group["last"],
            window=group["window"],
            proof=proof,
        )
    return None


def _adjacent_groups(left, right):
    return (
        right is not None
        and right["page"] == left["page"] + 1
        and left["window"] == right["window"]
        and left["last"] == right["last"]
        and right["start"] in (left["start"], left["start"] + 1)
        and right["start"] <= left["page"] < right["page"] < left["start"] + 15
    )


def _valid_join(snapshots, shared, stamps):
    if not shared:
        return True
    previous = list(snapshots[-1].items())
    current = list(stamps.items())
    count = len(shared)
    return (
        count < min(len(previous), len(current))
        and previous[-count:] == current[:count]
        and not any(shared & earlier.keys() for earlier in snapshots[:-1])
    )


def _latest_urls(listing, *, long_date=False):
    if listing["search_pos"] is not None:
        return []
    urls = [listing["url"]] if _single_page_posts(listing) else _numbered_urls(listing)
    return urls if long_date or len(urls) <= 3 else []


def _merge_pages(pages):
    merged = {}
    for index, stamps in enumerate(pages):
        if not stamps or not _valid_join(pages[:index], merged.keys() & stamps.keys(), stamps):
            return {}
        merged.update(stamps)
    return merged


def _recheck_dated_pages(landing, proofs, read, result):
    urls = _numbered_urls(landing)
    total = len(urls)
    if not 2 <= total <= 3 or len(proofs) != total or landing["page"] != total:
        return {}
    snapshots = []
    for index in reversed(range(total)):
        again = read(urls[index])
        if again is None:
            return None
        stamps = _post_times(again)
        if _numbered_urls(again) != urls or _page_proof(urls, stamps) != proofs[index]:
            result["dated_page_changed"] = index + 1
            return {}
        snapshots.append(stamps)
    dated = _merge_pages(snapshots[::-1])
    if dated:
        result["dated_rechecked_pages"] = list(range(total, 0, -1))
    return dated


def _compare_latest_pages(head, landing, day, proofs, read, result):
    urls = _latest_urls(head)
    if not urls:
        return False
    single = _single_page_posts(landing)
    dated = _post_times(landing) if single else _recheck_dated_pages(landing, proofs, read, result)
    if dated is None:
        return None
    first = _post_times(head)
    if (
        not first
        or (single and (len(urls) == 1 or not dated.keys() - first.keys()))
        or any(dated.get(post) != stamp for post, stamp in first.items() if stamp[:10] <= day)
        or not any(t[:10] == day for t in dated.values())
    ):
        return False
    result["latest_compared_pages"] = [1]
    snapshots = [first]
    combined = first.copy()
    has_overlap = False
    for number, url in enumerate(urls[1:], 2):
        listing = read(url)
        if listing is None:
            return None
        if _latest_urls(listing) != urls:
            return False
        stamps = _post_times(listing)
        if not stamps:
            return False
        shared = combined.keys() & stamps.keys()
        if shared:
            if not _valid_join(snapshots, shared, stamps):
                return False
            has_overlap = True
        snapshots.append(stamps)
        combined.update(stamps)
        result["latest_compared_pages"].append(number)
    if dated != {post: stamp for post, stamp in combined.items() if stamp[:10] <= day}:
        return False
    # An overlapping boundary needs a second observation of every page in reverse order.
    pages_to_recheck = range(len(urls) - 1, -1, -1) if has_overlap else [0]
    for index in pages_to_recheck:
        again = read(urls[index])
        if again is None:
            return None
        if _latest_urls(again) != urls:
            return False
        stamps = _post_times(again)
        expected = snapshots[index]
        if stamps != expected or (has_overlap and list(stamps) != list(expected)):
            return False
    if has_overlap:
        result["latest_overlap_verified"] = True
    return True


def _write_date_checkpoint(db, scope, day, key, saved, replacement):
    with db:
        if not _remove_checkpoint(db, key, saved, active_lookup=(scope, day)):
            return False
        if replacement is None:
            return True
        return db.execute(
            "INSERT OR IGNORE INTO period_scan_progress"
            "(scope,page,search_pos,boundary,previous_windows)"
            " SELECT ?,?,?,?,? WHERE EXISTS"
            " (SELECT 1 FROM period_lookup_days WHERE scope=? AND lookup_day=?)",
            (key, *replacement, scope, day),
        ).rowcount


def _replace_date_checkpoint(db, scope, day, key, saved, replacement):
    current, previous = _date_checkpoints(saved)
    page, position, boundary, history = replacement
    if current and current[1] != position:
        # Older, unscoped records already require a fresh start at page one.
        old = json.loads(current[2])
        previous = (
            current
            if isinstance(old, dict) and ("scoped_boundary" in old or "verification" in old)
            else None
        )
    if previous:
        checkpoint = json.loads(boundary)
        checkpoint["previous_position"] = previous
        replacement = (page, position, json.dumps(checkpoint), history)
    if _write_date_checkpoint(db, scope, day, key, saved, replacement):
        return replacement
    return None


def _restart_date_checkpoint(db, scope, day, key, saved, position):
    # A failed recheck invalidates only the position actually observed.
    if saved and saved[1] == position:
        _, previous = _date_checkpoints(saved)
        _write_date_checkpoint(db, scope, day, key, saved, previous)


def _verify_long_date(db, profile, day, head, saved, checkpoint, read, stopped, limit, result):
    """Resume verified list reads without repeating a full gallery window in one turn."""
    key = _lookup_progress_key(profile, day)
    total, position, _, history = saved
    state = checkpoint["verification"]
    proofs = checkpoint["dated_page_proofs"]
    dated_urls = [
        build_list_url(
            profile.kind, profile.gallery, profile.keyword, n, position, search_type=profile.search
        )
        for n in range(1, total + 1)
    ]
    latest_urls = _latest_urls(head, long_date=True)
    dated, latest = state["dated_reverse"], state["latest"]
    if _page_proof(latest_urls, _post_times(head)) != state["head_proof"]:
        _restart_date_checkpoint(db, profile.identity(), day, key, saved, position)
        return result | {"status": "period_restart"}

    def next_page():
        if len(dated) < total:
            return "dated_reverse", total - len(dated)
        if len(latest) < len(latest_urls):
            return "latest", len(latest) + 1
        return "latest_reverse", len(latest_urls) - state["latest_checked"]

    for _ in range(limit):
        if stopped():
            return result | {"status": "cancelled"}
        phase, number = next_page()
        urls = dated_urls if phase == "dated_reverse" else latest_urls
        listing = read(urls[number - 1])
        if listing is None:
            return result
        stamps = _post_times(listing)
        valid = bool(stamps)
        if phase == "dated_reverse":
            valid = (
                valid
                and _numbered_urls(listing) == urls
                and _page_proof(urls, stamps) == proofs[number - 1]
            )
            dated.append(stamps)
        else:
            valid = valid and _latest_urls(listing, long_date=True) == urls
            if phase == "latest":
                latest.append(stamps)
            else:
                valid = valid and list(stamps.items()) == list(latest[number - 1].items())
                state["latest_checked"] += 1
        # Check both complete sets before spending requests on the final reverse pass.
        if (
            valid
            and len(dated) == total
            and len(latest) == len(latest_urls)
            and not state["latest_checked"]
        ):
            landed = _merge_pages(dated[::-1])
            combined = _merge_pages(latest)
            valid = any(t[:10] == day for t in landed.values()) and landed == {
                post: t for post, t in combined.items() if t[:10] <= day
            }
        if stopped():
            return result | {"status": "cancelled"}
        result.setdefault("verification_reads", []).append([phase, number])
        if not valid:
            _restart_date_checkpoint(db, profile.identity(), day, key, saved, position)
            return result | {"status": "period_restart"}
        if state["latest_checked"] == len(latest_urls):
            with db:
                if not _remove_checkpoint(db, key, saved, active_lookup=(profile.identity(), day)):
                    return result | {"status": "period_restart"}
                result.update(_advance_lookup_day(db, profile, day, "long_numbered_pages"))
            return result | {"status": "period_unconfirmed"}
        replacement = (total, position, json.dumps(checkpoint), history)
        saved = _replace_date_checkpoint(db, profile.identity(), day, key, saved, replacement)
        if not saved:
            return result | {"status": "period_restart"}
    return result | {"status": "period_page_limit", "verification_next": next_page()}


def _date_window_end(listing, lookup_head=None, lookup_day=None):
    if _numbered_window_ended(listing):
        return "numbered"
    if lookup_head is not None and (posts := _single_page_posts(listing)):
        latest = _single_page_posts(lookup_head)
        if posts == latest:
            return "single_page"
        if lookup_day and posts < latest and _matches_through_day(listing, lookup_head, lookup_day):
            return "dated_subset"
    navigation = listing["period_navigation"]
    if (
        navigation["source"] != "gallery_empty"
        or listing["status"] != "empty"
        or listing["page"] != 1
        or listing["counts"]["pagination_excluded"]
    ):
        return None
    # gallery_empty has only visible, labelled previous/next window controls.
    # The parser marks next_search only for a single unambiguous destination.
    links = listing["pagination_candidates"]
    if any(
        link["page"] != 1 or link["search_pos"] in {None, listing["search_pos"]} for link in links
    ):
        return None
    if len(links) == 1 and navigation.get("previous_search_only"):
        return "empty"
    if len(links) in (1, 2) and sum(link.get("label_kind") == "next_search" for link in links) == 1:
        return "empty"
    return None


def scan_date_pages(
    db,
    profile,
    page,
    panel,
    bounds,
    now,
    *,
    page_limit,
    head=None,
    latest_due=None,
    date_position=None,
    lookup_day=None,
    lookup_head=None,
    visit_document=visit,
    pending_target=None,
):
    """Queue dated rows. A supplied current head is already counted by the monitor."""
    scope = profile.identity()
    # The sequential scan and the fast-move scan share candidates but own different checkpoints.
    progress_key = scope if date_position is None else _lookup_progress_key(profile, lookup_day)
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
        before_start=0,
        in_range=0,
        outside=0,
        unknown=0,
        pending_candidates=_pending_count(db, scope),
    )
    if date_position is None and (due := period_recheck_kst(db, scope, now())):
        return result | {"status": "period_unconfirmed", "history_recheck_kst": due}
    saved = db.execute(
        "SELECT page,search_pos,boundary,previous_windows FROM period_scan_progress WHERE scope=?",
        (progress_key,),
    ).fetchone()
    url = build_list_url(
        profile.kind,
        profile.gallery,
        profile.keyword,
        search_pos=date_position,
        search_type=profile.search,
    )

    def read_comparison_page(target):
        panel.update("날짜 조회 결과와 최신 목록을 대조 중")
        observed = _read_list(
            db,
            profile,
            page,
            target,
            result,
            now,
            panel.wait,
            panel.stopped,
            visit_document=visit_document,
        )
        if observed is not None:
            result["list_pages"] += 1
        return observed

    # Keep the prior cursor as the expected DB row until the new route has
    # a checkpoint or a verified end. An interrupted first read can be retried.
    position_changed = saved is not None and date_position is not None and saved[1] != date_position
    current = saved
    if date_position is not None and saved:
        current, previous = _date_checkpoints(saved)
        if position_changed and previous and previous[1] == date_position:
            # Both positions were previously confirmed. Switch their roles atomically,
            # then apply the same boundary and link checks as an uninterrupted resume.
            saved = _replace_date_checkpoint(db, scope, lookup_day, progress_key, saved, previous)
            if not saved:
                return result | {"status": "period_restart"}
            current = previous
            position_changed = False
            result["returning_position_page"] = current[0]

    def restart():
        if date_position is None:
            with db:
                _remove_checkpoint(db, progress_key, saved)
        else:
            _restart_date_checkpoint(db, scope, lookup_day, progress_key, saved, date_position)
        return result | {"status": "period_restart"}

    previous_windows = []
    dated_proofs = []
    anchor = None
    previous_group = None
    recheck_previous = None
    confirm_group_end = False
    if saved and not position_changed:
        number, position, boundary_json, history = current
        checkpoint = json.loads(boundary_json)
        if (
            date_position is not None
            and lookup_head
            and isinstance(checkpoint, dict)
            and "verification" in checkpoint
        ):
            return _verify_long_date(
                db,
                profile,
                lookup_day,
                lookup_head,
                saved,
                checkpoint,
                read_comparison_page,
                panel.stopped,
                page_limit,
                result,
            )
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
            confirm_group_end = checkpoint.get("confirm_group_end") is True
            if date_position is not None and (recheck_previous := checkpoint.get("previous_group")):
                url = build_list_url(
                    profile.kind,
                    profile.gallery,
                    profile.keyword,
                    number - 1,
                    position,
                    search_type=profile.search,
                )
            dated_proofs = checkpoint.get("dated_page_proofs", [])[: number - 1]
            previous_windows = json.loads(history)
        else:
            # Older versions could have arrived here via another widget's links.
            result["restarted_legacy_checkpoint"] = True

    for index in range(page_limit):
        changed_landing = position_changed and index == 0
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
            if date_position is not None:
                label = f"{lookup_day} 위치" if lookup_day else "종료일 위치"
            progress = f"{label} 목록 {index + 1}/{page_limit}쪽 확인 중"
            if pending_target is not None:
                progress += f" · 대기 {result['pending_candidates']:,}/{pending_target:,}건"
            panel.update(progress)
            listing = _read_list(
                db,
                profile,
                page,
                url,
                result,
                now,
                panel.wait,
                panel.stopped,
                visit_document=visit_document,
            )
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
        group = _group_record(listing) if date_position is not None else None
        if recheck_previous is not None:
            if group != recheck_previous:
                return restart()
            previous_group = group
            recheck_previous = None
            url = build_list_url(
                profile.kind,
                profile.gallery,
                profile.keyword,
                saved[0],
                saved[1],
                search_type=profile.search,
            )
            continue
        if previous_group and not _adjacent_groups(previous_group, group):
            return restart()
        if changed_landing:
            result["date_position_changed"] = True
        if listing["status"] == "empty":
            result["empty_pages"] += 1
        rows = listing["rows"]
        successor = _next_page(
            listing, previous_windows, same_window_only=date_position is not None
        )
        next_url = successor["canonical_url"] if successor else None
        boundary = sorted(row["post_id"] for row in rows)
        # Empty search windows may have a visible next-search link. On replay,
        # require both the explicit empty marker and the same observed route.
        if listing["status"] == "empty" and successor:
            boundary = {"empty_next": next_url}
        counts = dict(in_range=0, outside=0, unknown=0, new_candidates=0, before_start=0)
        _queue_rows(
            db,
            scope,
            rows,
            bounds,
            now().isoformat(),
            counts,
            from_date_position=date_position is not None,
        )
        if date_position is not None:
            result.setdefault("confirmed_pages", []).append(number)
        rejected = listing["counts"]["pagination_excluded"]
        result["last_page_evidence"] = {
            "navigation": listing["period_navigation"],
            "rows": len(rows),
            "before_start": counts["before_start"],
            "rejected_links": sum(
                n for key, n in rejected.items() if key not in {"current_document", "duplicate"}
            ),
        }
        for key, count in counts.items():
            result[key] = result.get(key, 0) + count
        result["pending_candidates"] = _pending_count(db, scope)
        if changed_landing and panel.stopped():
            return result | {"status": "cancelled"}
        proof = None
        if date_position is not None and lookup_day and (numbered_urls := _numbered_urls(listing)):
            proof = _page_proof(numbered_urls, _post_times(listing))
        if anchor is not None:
            # An identical set of matching posts can acquire a different search cursor.
            # Checkpoints from alpha.103/104 only recorded that route for empty pages.
            old_proofs = checkpoint.get("dated_page_proofs")
            if (
                boundary != anchor
                or checkpoint.get("next_url", next_url) != next_url
                or (checkpoint.get("number_group") and checkpoint["number_group"] != group)
                or (old_proofs and old_proofs[-1] != proof)
            ):
                # A changed page can skip unseen results. Replay from page one
                # next time; already queued or inspected posts remain deduplicated.
                return restart()
            if previous_group:
                result["rechecked_group_pages"] = [previous_group["page"], number]
            result["resumed"] = True
            anchor = None
        if proof and len(dated_proofs) == number - 1:
            dated_proofs.append(proof)
        else:
            dated_proofs = []
        if date_position is not None and successor is None:
            # Reset this day's page and advance the lookup date in the same commit.
            # A stale window may still queue rows but cannot advance another active date.
            end_reason = _date_window_end(listing, lookup_head, lookup_day) if lookup_day else None
            if end_reason == "numbered" and listing["period_navigation"].get("number_group"):
                if not group or not previous_group or group["last"] != number:
                    return restart()
                if not confirm_group_end:
                    # Queue the last page now. Reobserve both sides of the final link
                    # before consuming the date, even if Stop arrived during this read.
                    progress = dict(
                        scoped_boundary=boundary,
                        next_url=None,
                        number_group=group,
                        previous_group=previous_group,
                        confirm_group_end=True,
                    )
                    replacement = (
                        number,
                        position,
                        json.dumps(progress),
                        json.dumps(previous_windows),
                    )
                    if not _replace_date_checkpoint(
                        db, scope, lookup_day, progress_key, saved, replacement
                    ):
                        return result | {"status": "period_restart"}
                    result["group_end_pending"] = [number - 1, number]
                    return result | {
                        "status": "cancelled" if panel.stopped() else "period_page_limit"
                    }
                if panel.stopped():
                    return result | {"status": "cancelled"}
                end_reason = "confirmed_group_end"
            if not end_reason and lookup_head and lookup_day:
                if len(dated_proofs) >= 4:
                    latest_urls = _latest_urls(lookup_head, long_date=True)
                    first = _post_times(lookup_head)
                    if head_proof := _page_proof(latest_urls, first):
                        state = dict(
                            head_proof=head_proof,
                            dated_reverse=[],
                            latest=[first],
                            latest_checked=0,
                        )
                        progress = dict(dated_page_proofs=dated_proofs, verification=state)
                        replacement = (
                            number,
                            position,
                            json.dumps(progress),
                            json.dumps(previous_windows),
                        )
                        if not _replace_date_checkpoint(
                            db, scope, lookup_day, progress_key, saved, replacement
                        ):
                            return result | {"status": "period_restart"}
                        return result | {
                            "status": "period_page_limit",
                            "verification_next": ("dated_reverse", number),
                        }
                matched = _compare_latest_pages(
                    lookup_head, listing, lookup_day, dated_proofs, read_comparison_page, result
                )
                if panel.stopped():
                    return result | {"status": "cancelled"}
                if matched is None:
                    return result
                if matched:
                    end_reason = "latest_numbered_pages"
            if end_reason:
                with db:
                    if not _remove_checkpoint(
                        db, progress_key, saved, active_lookup=(scope, lookup_day)
                    ):
                        return result | {"status": "period_restart"}
                    result.update(_advance_lookup_day(db, profile, lookup_day, end_reason))
            elif not changed_landing:
                _restart_date_checkpoint(db, scope, lookup_day, progress_key, saved, date_position)
            result["status"] = "period_unconfirmed"
            break
        progress = {"scoped_boundary": boundary, "next_url": next_url}
        if group:
            progress["number_group"] = group
            if previous_group and (
                previous_group["start"] != group["start"] or group["start"] + 14 == group["last"]
            ):
                progress["previous_group"] = previous_group
        previous_group = group
        if dated_proofs:
            progress["dated_page_proofs"] = dated_proofs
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
        replacement = (number, position, json.dumps(progress), json.dumps(previous_windows))
        if date_position is not None and lookup_day:
            saved = _replace_date_checkpoint(
                db, scope, lookup_day, progress_key, saved, replacement
            )
            if not saved:
                return result | {"status": "period_restart"}
        else:
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO period_scan_progress"
                    "(scope,page,search_pos,boundary,previous_windows) VALUES(?,?,?,?,?)",
                    (progress_key, *replacement),
                )
            saved = replacement
        if pending_target is not None:
            if result["pending_candidates"] >= pending_target:
                return result | {"status": "pending_target_reached"}
            if rows and counts["before_start"] == len(rows):
                return result | {"status": "before_search_start"}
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
