"""Measure the files referenced by a gallery's saved response records."""

import json
import re
import stat
from dataclasses import dataclass

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import ArtifactError, _relative_path
from image_monitor.configured_search import DEFAULTS, SearchProfile
from image_monitor.recorded_save import image_folder

MIB = 1024**2
MAX_ALERT_MIB = (2**63 - 1) // MIB


@dataclass(frozen=True)
class GalleryStorageAlert:
    mib: int

    @classmethod
    def parse(cls, text):
        if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,13}", text):
            raise ValueError("용량 알림 기준을 MiB 단위의 정수로 입력하세요. 0은 해제입니다.")
        value = int(text)
        if value > MAX_ALERT_MIB:
            raise ValueError(f"용량 알림 기준은 {MAX_ALERT_MIB:,} MiB까지 입력할 수 있습니다.")
        return cls(value)


def _record_scopes(db):
    groups = {}
    for kind, gallery, scope in db.execute(
        """SELECT json_extract(scope,'$[0]'),json_extract(scope,'$[1]'),scope
           FROM (SELECT DISTINCT scope FROM saved_response_files) WHERE json_valid(scope)"""
    ):
        groups.setdefault((kind, gallery), []).append(scope)
    return groups


def gallery_storage(db, profile, save_root, *, update_alert=None):
    scopes = _record_scopes(db).get((profile.kind, profile.gallery), [])
    return _gallery_storage(db, profile, save_root, scopes, update_alert)


def _gallery_storage(db, profile, save_root, scopes, update_alert=None):
    paths = db.execute(
        """SELECT post, body_order, relative_path, COUNT(*), COUNT(DISTINCT scope)
           FROM saved_response_files WHERE scope IN (SELECT value FROM json_each(?))
           GROUP BY post, body_order, relative_path""",
        (json.dumps(scopes),),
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
    gallery = (profile.kind, profile.gallery)
    if update_alert is not None:
        with db:
            if update_alert.mib:
                db.execute(
                    "INSERT INTO gallery_storage_alerts(kind,gallery,mib) VALUES(?,?,?) "
                    "ON CONFLICT(kind,gallery) DO UPDATE SET mib=excluded.mib",
                    (*gallery, update_alert.mib),
                )
            else:
                db.execute("DELETE FROM gallery_storage_alerts WHERE kind=? AND gallery=?", gallery)
    row = db.execute(
        "SELECT mib FROM gallery_storage_alerts WHERE kind=? AND gallery=?", gallery
    ).fetchone()
    alert_mib = row[0] if row else 0
    state = "off"
    if alert_mib:
        if total_bytes >= alert_mib * MIB:
            state = "reached"
        elif unreadable:
            state = "incomplete"
        else:
            state = "below"
    return {
        "alert_updated": update_alert is not None,
        "alert_mib": alert_mib,
        "alert_state": state,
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


def storage_overview(db, save_root):
    scopes = _record_scopes(db)
    rows = []
    for kind, gallery in db.execute(
        """SELECT DISTINCT json_extract(scope,'$[0]'), json_extract(scope,'$[1]')
           FROM search_profiles WHERE json_valid(scope) ORDER BY 1,2"""
    ):
        profile = SearchProfile.parse(DEFAULTS | {"kind": kind, "gallery": gallery})
        usage = _gallery_storage(db, profile, save_root, scopes.get((kind, gallery), []))
        rows.append(((kind, gallery), usage))

    priority = {"reached": 0, "incomplete": 1, "below": 2, "off": 3}
    rows.sort(key=lambda row: (priority[row[1]["alert_state"]], -row[1]["existing_bytes"]))
    counts = dict.fromkeys(priority, 0)
    public_rows = []
    for _, usage in rows:
        counts[usage["alert_state"]] += 1
        public_rows.append(
            {
                key: usage[key]
                for key in (
                    "existing_files",
                    "existing_bytes",
                    "alert_mib",
                    "alert_state",
                    "missing_paths",
                    "unreadable_paths",
                )
            }
        )
    report = {
        "version": PUBLIC_VERSION,
        "mode": "gallery_storage_overview",
        "status": "gallery_storage_checked",
        "galleries_checked": len(rows),
        "alert_counts": counts,
        "galleries": public_rows,
        "list_pages": 0,
        "detail_pages": 0,
        "saved_files": 0,
    }
    return report, [identity for identity, _ in rows]
