"""Measure the files referenced by a gallery's saved response records."""

import re
import stat

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import ArtifactError, _relative_path
from image_monitor.recorded_save import image_folder


def gallery_storage(db, profile, save_root):
    # A search identity is a JSON array beginning with gallery kind and ID.
    # Filter distinct identities first so SQLite can use the scope-leading key.
    paths = db.execute(
        """WITH scopes AS (SELECT DISTINCT scope FROM saved_response_files)
           SELECT post, body_order, relative_path, COUNT(*), COUNT(DISTINCT scope)
           FROM saved_response_files WHERE scope IN (
               SELECT scope FROM scopes WHERE CASE WHEN json_valid(scope) THEN
                   json_extract(scope,'$[0]')=? AND json_extract(scope,'$[1]')=? END)
           GROUP BY post, body_order, relative_path""",
        (profile.kind, profile.gallery),
    )
    records = recorded_paths = shared_paths = missing = unreadable = aliases = total_bytes = 0
    seen = set()
    for post, order, relative, record_count, scope_count in paths:
        records += record_count
        recorded_paths += 1
        shared_paths += scope_count > 1
        try:
            if not re.fullmatch(r"[0-9]{1,20}", post) or type(order) is not int or order < 1:
                raise ArtifactError("invalid_image_folder")
            path = _relative_path(save_root / image_folder(profile, post, order), relative)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ArtifactError("not_a_file")
        except FileNotFoundError:
            missing += 1
            continue
        except (OSError, ArtifactError):
            unreadable += 1
            continue
        identity = (info.st_dev, info.st_ino) if info.st_ino else path
        if identity in seen:
            aliases += 1
            continue
        seen.add(identity)
        total_bytes += info.st_size
    return {
        "version": PUBLIC_VERSION,
        "status": "gallery_storage_checked",
        "mode": "gallery_storage",
        "saved_records": records,
        "recorded_paths": recorded_paths,
        "shared_search_paths": shared_paths,
        "existing_files": len(seen),
        "existing_bytes": total_bytes,
        "alias_paths": aliases,
        "missing_paths": missing,
        "unreadable_paths": unreadable,
        "list_pages": 0,
        "detail_pages": 0,
        "saved_files": 0,
    }
