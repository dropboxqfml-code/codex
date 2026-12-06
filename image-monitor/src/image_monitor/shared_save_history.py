"""Read the two selected searches' saved-file records and verify their common files."""

import re
from dataclasses import dataclass

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import ArtifactError, _relative_path
from image_monitor.configured_search import SearchProfile
from image_monitor.recorded_save import MAX_BYTES, image_folder
from image_monitor.validation import VerificationContentMismatch, VerificationError, verify_image


@dataclass(frozen=True)
class SharedSaveHistory:
    second: SearchProfile
    recent: bool = False

    def run(self, db, first, save_root):
        report = {
            "version": PUBLIC_VERSION,
            "browser": first.browser,
            "mode": "shared_save_history",
            "status": "shared_history_checked",
            "shared_post_found": False,
            "list_pages": 0,
            "detail_pages": 0,
            "saved_files": 0,
        }
        if self.recent:
            report.update(posts_checked=0, more_posts=False, posts=[])
        if (first.kind, first.gallery) != (self.second.kind, self.second.gallery):
            return report
        scopes = (first.identity(), self.second.identity())
        if scopes[0] == scopes[1]:
            raise ValueError("서로 다른 저장 검색 두 개를 선택하세요.")
        limit = 5 if self.recent else 1
        rows = db.execute(
            """SELECT a.post FROM saved_response_files a
               WHERE a.scope=? AND a.browser=? AND EXISTS (
                   SELECT 1 FROM saved_response_files b
                   WHERE b.scope=? AND b.browser=a.browser AND b.post=a.post)
               GROUP BY a.post ORDER BY MAX(a.rowid) DESC LIMIT ?""",
            (scopes[0], first.browser, scopes[1], limit + 1),
        ).fetchall()
        if not rows:
            return report
        posts = [_check_post(db, first, scopes, post_id, save_root) for (post_id,) in rows[:limit]]
        report["shared_post_found"] = True
        if not self.recent:
            return report | posts[0]
        return report | {
            "posts_checked": len(posts),
            "more_posts": len(rows) > limit,
            "posts": posts,
            "search_record_counts": [
                sum(p["search_record_counts"][i] for p in posts) for i in (0, 1)
            ],
            "matching_records": sum(p["matching_records"] for p in posts),
            "shared_files": sum(p["shared_files"] for p in posts),
            "file_checks": {
                key: sum(p["file_checks"][key] for p in posts) for key in posts[0]["file_checks"]
            },
        }


def _check_post(db, first, scopes, post_id, save_root):
    records = [
        set(
            db.execute(
                """SELECT stable_key,body_order,relative_path,sha256 FROM saved_response_files
               WHERE scope=? AND post=? AND browser=?""",
                (scope, post_id, first.browser),
            )
        )
        for scope in scopes
    ]
    common = records[0] & records[1]
    files = {}
    for _, order, relative, digest in common:
        files.setdefault((order, relative), set()).add(digest)
    counts = dict(verified=0, missing=0, changed=0, unverified=0)
    for (order, relative), digests in files.items():
        if len(digests) != 1:
            counts["unverified"] += 1
            continue
        (digest,) = digests
        try:
            if not re.fullmatch(r"[0-9]+", post_id) or type(order) is not int or order < 1:
                raise ArtifactError("invalid_image_folder")
            path = _relative_path(save_root / image_folder(first, post_id, order), relative)
            path.stat()
            verify_image(path, writer_finished=True, expected_sha256=digest, max_bytes=MAX_BYTES)
        except FileNotFoundError:
            counts["missing"] += 1
        except VerificationContentMismatch:
            counts["changed"] += 1
        except (OSError, ArtifactError, VerificationError):
            counts["unverified"] += 1
        else:
            counts["verified"] += 1
    return {
        "search_record_counts": [len(group) for group in records],
        "matching_records": len(common),
        "shared_files": len(files),
        "file_checks": counts,
    }
