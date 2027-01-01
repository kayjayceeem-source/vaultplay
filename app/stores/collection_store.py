"""v0.2.6: automatic "업로드" collection and collection-as-folder upload targets.

Direct uploads (POST /api/upload) are filed into a per-owner collection named
UPLOAD_COLLECTION_NAME. An upload may also name a target collection
(?collection_id=) or a dropped folder (?folder_name=); the media is then linked
to that collection as well. All helpers take an open connection so callers can
keep validation and linking inside one transaction.
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..auth import utc_now_iso
from ..db import db_conn

UPLOAD_COLLECTION_NAME = "업로드"
UPLOAD_CHANNEL = "직접 업로드"
# Same limit as CollectionCreate.name in routes_library.py.
MAX_COLLECTION_NAME_LEN = 120
MAX_COLLECTION_ID_LEN = 64
BACKFILL_FLAG = "backfilled_uploads_collection_v026"


@dataclass(frozen=True)
class CollectionRef:
    id: str
    name: str

    def as_dict(self) -> dict[str, str]:
        return {"id": self.id, "name": self.name}


def sanitize_folder_name(raw: str | None) -> str | None:
    """Return a usable collection name for a dropped folder, or None to ignore it.

    Ignored (upload still succeeds, only "업로드" is used): empty/whitespace,
    control characters, names longer than collection creation allows, and the
    reserved "업로드" name (which would otherwise duplicate the auto collection).
    """
    if raw is None:
        return None
    name = raw.strip()
    if not name or name == UPLOAD_COLLECTION_NAME:
        return None
    if len(name) > MAX_COLLECTION_NAME_LEN:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return None
    return name


def find_owned_collection(
    con: sqlite3.Connection, owner_id: int, collection_id: str
) -> CollectionRef | None:
    """Look up a collection only if it belongs to owner_id (no cross-user leak)."""
    if not collection_id or len(collection_id) > MAX_COLLECTION_ID_LEN:
        return None
    row = con.execute(
        "SELECT id, name FROM collections WHERE id = ? AND owner_id = ?",
        (collection_id, owner_id),
    ).fetchone()
    if row is None:
        return None
    return CollectionRef(str(row["id"]), str(row["name"]))


def ensure_named_collection(
    con: sqlite3.Connection, owner_id: int, name: str
) -> CollectionRef:
    """Find the owner's oldest collection with this exact name, or create it."""
    row = con.execute(
        "SELECT id, name FROM collections WHERE owner_id = ? AND name = ? "
        "ORDER BY created_at ASC, id ASC LIMIT 1",
        (owner_id, name),
    ).fetchone()
    if row is not None:
        return CollectionRef(str(row["id"]), str(row["name"]))
    cid = uuid.uuid4().hex
    con.execute(
        "INSERT INTO collections (id, owner_id, name, description, created_at) "
        "VALUES (?, ?, ?, '', ?)",
        (cid, owner_id, name, utc_now_iso()),
    )
    return CollectionRef(cid, name)


def link_media_to_collection(
    con: sqlite3.Connection, collection_id: str, media_id: str
) -> bool:
    """Append media to a collection unless already linked. Returns True if added."""
    exists = con.execute(
        "SELECT 1 FROM collection_items WHERE collection_id = ? AND media_id = ?",
        (collection_id, media_id),
    ).fetchone()
    if exists is not None:
        return False
    pos_row = con.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos "
        "FROM collection_items WHERE collection_id = ?",
        (collection_id,),
    ).fetchone()
    con.execute(
        "INSERT OR IGNORE INTO collection_items "
        "(collection_id, media_id, position, added_at) VALUES (?, ?, ?, ?)",
        (collection_id, media_id, int(pos_row["next_pos"]), utc_now_iso()),
    )
    return True


def file_uploaded_media(
    db_path: Path,
    owner_id: int,
    media_id: str,
    *,
    target_collection_id: str | None,
    folder_name: str | None,
) -> tuple[CollectionRef | None, list[CollectionRef], bool]:
    """Link media to "업로드" and to the requested target, in one transaction.

    target_collection_id must already have been validated as owned by owner_id.
    It takes precedence over folder_name. Returns (target, newly_added).

    v0.2.6.1 (L2): a duplicate upload can match an item that sits in Trash.
    Such an item is invisible in every collection, so nothing is linked (and no
    folder collection is created) and (None, [], True) is returned instead.
    """
    with db_conn(db_path) as con:
        # Serialize concurrent uploads so two first uploads cannot both create "업로드".
        con.execute("BEGIN IMMEDIATE")
        trashed = con.execute(
            "SELECT 1 FROM media_items "
            "WHERE id = ? AND owner_id = ? AND deleted_at IS NOT NULL",
            (media_id, owner_id),
        ).fetchone()
        if trashed is not None:
            return None, [], True
        added: list[CollectionRef] = []
        uploads = ensure_named_collection(con, owner_id, UPLOAD_COLLECTION_NAME)
        if link_media_to_collection(con, uploads.id, media_id):
            added.append(uploads)

        target: CollectionRef | None = None
        if target_collection_id:
            target = find_owned_collection(con, owner_id, target_collection_id)
        else:
            clean = sanitize_folder_name(folder_name)
            if clean is not None:
                target = ensure_named_collection(con, owner_id, clean)

        if target is not None and target.id != uploads.id:
            if link_media_to_collection(con, target.id, media_id):
                added.append(target)
        elif target is not None:
            target = uploads
    return target, added, False


def owned_media_exists(db_path: Path, owner_id: int, media_id: str) -> bool:
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT 1 FROM media_items WHERE id = ? AND owner_id = ?",
            (media_id, owner_id),
        ).fetchone()
    return row is not None


def backfill_uploads_collection_once(con: sqlite3.Connection) -> None:
    """One-time migration: file existing direct uploads into "업로드" per owner.

    Guarded by schema_meta so it runs once per database. If a user later deletes
    or empties their "업로드" collection, restarts never resurrect it.
    """
    con.execute(
        "CREATE TABLE IF NOT EXISTS schema_meta ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    done = con.execute(
        "SELECT 1 FROM schema_meta WHERE key = ?", (BACKFILL_FLAG,)
    ).fetchone()
    if done is not None:
        return
    owners = con.execute(
        "SELECT DISTINCT owner_id FROM media_items "
        "WHERE channel = ? AND deleted_at IS NULL",
        (UPLOAD_CHANNEL,),
    ).fetchall()
    for owner_row in owners:
        owner_id = int(owner_row["owner_id"])
        uploads = ensure_named_collection(con, owner_id, UPLOAD_COLLECTION_NAME)
        media_rows = con.execute(
            "SELECT id FROM media_items "
            "WHERE owner_id = ? AND channel = ? AND deleted_at IS NULL "
            "ORDER BY ingested_at ASC, id ASC",
            (owner_id, UPLOAD_CHANNEL),
        ).fetchall()
        for media_row in media_rows:
            link_media_to_collection(con, uploads.id, str(media_row["id"]))
    con.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, '1')",
        (BACKFILL_FLAG,),
    )


from ..hooks import register_hook as _register_hook
_register_hook("backfill_uploads_collection_once", backfill_uploads_collection_once)
