"""Export one saved search's current deferred and unavailable posts."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import ArtifactError, _plain_path
from image_monitor.configured_search import SCOPE_FIELDS


def export_queue_issues(db, profile, work_root):
    posts = []
    unavailable_count = 0
    for post, attempts, first_seen, unavailable, retry_at in db.execute(
        """SELECT post,attempts,first_seen,unavailable,retry_after_utc
           FROM search_candidates WHERE scope=? AND (unavailable=1 OR retry_after_utc<>'')
           ORDER BY unavailable DESC, retry_after_utc, first_seen, post""",
        (profile.identity(),),
    ):
        unavailable_count += bool(unavailable)
        posts.append(
            {
                "post": post,
                "state": "unavailable" if unavailable else "retry_scheduled",
                "attempts": attempts,
                "first_seen": first_seen,
                "retry_after_utc": None if unavailable else retry_at,
            }
        )
    now = datetime.now(UTC)
    snapshot = {
        "version": PUBLIC_VERSION,
        "exported_at_utc": now.isoformat(),
        "search": {key: getattr(profile, key) for key in SCOPE_FIELDS},
        "posts": posts,
    }
    report = {
        "version": PUBLIC_VERSION,
        "mode": "queue_issue_export",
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
        "exported_posts": len(posts),
        "unavailable_posts": unavailable_count,
        "retry_scheduled_posts": len(posts) - unavailable_count,
    }
