"""Export deferred and unavailable posts from saved searches."""

import json
import os
from datetime import UTC, datetime
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import ArtifactError, _plain_path
from image_monitor.configured_search import SCOPE_FIELDS


def _post_record(row):
    post, attempts, first_seen, unavailable, retry_at = row
    return {
        "post": post,
        "state": "unavailable" if unavailable else "retry_scheduled",
        "attempts": attempts,
        "first_seen": first_seen,
        "retry_after_utc": None if unavailable else retry_at,
    }


def export_queue_issues(db, profile, work_root):
    rows = db.execute(
        """SELECT post,attempts,first_seen,unavailable,retry_after_utc
           FROM search_candidates WHERE scope=? AND (unavailable=1 OR retry_after_utc<>'')
           ORDER BY unavailable DESC, retry_after_utc, first_seen, post""",
        (profile.identity(),),
    )
    posts = [_post_record(row) for row in rows]
    snapshot = {"search": {key: getattr(profile, key) for key in SCOPE_FIELDS}, "posts": posts}
    unavailable = sum(post["state"] == "unavailable" for post in posts)
    return _write_export(work_root, "queue_issue_export", snapshot, len(posts), unavailable)


def export_all_queue_issues(db, work_root):
    rows = db.execute(
        """SELECT p.scope,c.post,c.attempts,c.first_seen,c.unavailable,c.retry_after_utc
           FROM search_profiles p LEFT JOIN search_candidates c
               ON c.scope=p.scope AND (c.unavailable=1 OR c.retry_after_utc<>'')
           ORDER BY p.started DESC,p.rowid DESC,c.unavailable DESC,c.retry_after_utc,
                    c.first_seen,c.post"""
    )
    searches = []
    distinct_posts = set()
    entries = unavailable = checked = 0
    for scope, group in groupby(rows, itemgetter(0)):
        checked += 1
        posts = [_post_record(row[1:]) for row in group if row[1] is not None]
        if posts:
            search = dict(zip(SCOPE_FIELDS, json.loads(scope), strict=True))
            searches.append({"search": search, "posts": posts})
            for post in posts:
                distinct_posts.add((search["kind"], search["gallery"], post["post"]))
                unavailable += post["state"] == "unavailable"
            entries += len(posts)
    counts = {
        "searches_checked": checked,
        "searches_with_issues": len(searches),
        "distinct_posts": len(distinct_posts),
    }
    return _write_export(
        work_root,
        "all_queue_issue_export",
        {"searches": searches, **counts},
        entries,
        unavailable,
        **counts,
    )


def _write_export(work_root, mode, snapshot, entries, unavailable, **counts):
    now = datetime.now(UTC)
    snapshot = {"version": PUBLIC_VERSION, "exported_at_utc": now.isoformat(), **snapshot}
    report = {
        "version": PUBLIC_VERSION,
        "mode": mode,
        "list_pages": 0,
        "detail_pages": 0,
        "saved_files": 0,
    }
    name = f"queue-issues-{now:%Y%m%dT%H%M%SZ}-{uuid4().hex}.json"
    temporary = None
    try:
        directory = _plain_path(work_root / "exports")
        directory.mkdir(exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(snapshot, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(directory / name)
    except (OSError, ArtifactError) as error:
        return report | {"status": "queue_export_failed", "error_type": type(error).__name__}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return report | {
        "status": "queue_issues_exported",
        "export_file": name,
        "exported_posts": entries,
        "unavailable_posts": unavailable,
        "retry_scheduled_posts": entries - unavailable,
        **counts,
    }
