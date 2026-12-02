"""Packing verification (装箱核对) for delivery orders.

The warehouse packs a delivery list (交付清单) into numbered boxes.  For every
box the scanner submits the lid numbers (盖号) and body numbers (器身号) that
were actually scanned.  The rules implemented here, straight from the brief:

* Only item numbers that exist on the delivery list are accepted.
* Re-submitting a scan for an **open** box replaces that box's whole scan
  record and bumps its scan ``version`` (a rescan is a new version).
* The same item scanned several times inside one box counts once.
* The same item scanned in several *open* boxes is registered truthfully as
  a cross-box collision (撞号); nothing is hidden or merged away.
* A box can be sealed only when the client sends the exact scan version it
  checked (乐观版本号), the box holds at least one complete original kit, every
  scanned item is in the same box as its original partner (原配件), and none
  of the box's items has a current scan in another box.
* Seal failures return every reason and mutate nothing; all box records are
  preserved.  Sealed boxes are read-only: rescans are refused and an item that
  belongs to a sealed box cannot be entered into another box.

Persistence is SQLite (same database file as :mod:`app.store`); every accepted
scan version keeps its own item rows, so a sealed box's 实装清单 is the exact
snapshot of the version that was sealed.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .store import utc_now

ITEM_TYPES = ("lid", "body")
TYPE_CN = {"lid": "盖", "body": "器身"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS packing_deliveries (
    delivery_no TEXT PRIMARY KEY,
    note        TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS packing_manifest_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_no TEXT NOT NULL REFERENCES packing_deliveries(delivery_no) ON DELETE CASCADE,
    pair_seq    INTEGER NOT NULL,
    item_type   TEXT NOT NULL CHECK (item_type IN ('lid', 'body')),
    item_id     TEXT NOT NULL,
    partner_id  TEXT NOT NULL,
    UNIQUE (delivery_no, item_type, item_id)
);

CREATE TABLE IF NOT EXISTS packing_boxes (
    delivery_no    TEXT NOT NULL REFERENCES packing_deliveries(delivery_no) ON DELETE CASCADE,
    box_no         TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'sealed')),
    version        INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    sealed_at      TEXT,
    sealed_version INTEGER,
    PRIMARY KEY (delivery_no, box_no)
);

-- One row per scanned item *per scan version*.  Rows belonging to the box's
-- current version are the live record; older versions remain as audit/snapshot.
CREATE TABLE IF NOT EXISTS packing_scan_items (
    delivery_no TEXT NOT NULL,
    box_no      TEXT NOT NULL,
    version     INTEGER NOT NULL,
    item_type   TEXT NOT NULL CHECK (item_type IN ('lid', 'body')),
    item_id     TEXT NOT NULL,
    scanned_at  TEXT NOT NULL,
    PRIMARY KEY (delivery_no, box_no, version, item_type, item_id)
);

CREATE INDEX IF NOT EXISTS idx_packing_scan_delivery_item
    ON packing_scan_items(delivery_no, item_type, item_id);
"""


class PackingError(Exception):
    """Domain error carrying a stable machine-readable ``code`` and HTTP status."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def clean_ids(values: list[str] | tuple[str, ...] | None) -> list[str]:
    """Strip, drop empties and de-duplicate while keeping first-seen order."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in values or []:
        item = str(raw).strip()
        if not item or item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


class PackingStore:
    """Lock-serialised SQLite store for the packing-verification workflow."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    # ---------------------------------------------------------- delivery manifest

    def create_delivery(
        self, delivery_no: str, pairs: list[tuple[str, str]], note: str | None = None
    ) -> dict:
        delivery_no = delivery_no.strip()
        if not delivery_no:
            raise PackingError("invalid_delivery_no", "交付单号不能为空", 422)
        cleaned_pairs: list[tuple[str, str]] = []
        for lid, body in pairs:
            lid_id = str(lid).strip()
            body_id = str(body).strip()
            if not lid_id or not body_id:
                raise PackingError(
                    "invalid_manifest_pair", "交付清单中每一对都必须有盖号和器身号", 422
                )
            cleaned_pairs.append((lid_id, body_id))
        if not cleaned_pairs:
            raise PackingError("empty_manifest", "交付清单至少要有一套盖身件", 422)

        with self._transaction() as conn:
            exists = conn.execute(
                "SELECT 1 FROM packing_deliveries WHERE delivery_no = ?", (delivery_no,)
            ).fetchone()
            if exists is not None:
                raise PackingError(
                    "delivery_exists",
                    f"交付单 {delivery_no!r} 已存在",
                    409,
                    {"delivery_no": delivery_no},
                )

            seen_lids: dict[str, int] = {}
            seen_bodies: dict[str, int] = {}
            for seq, (lid_id, body_id) in enumerate(cleaned_pairs, start=1):
                if lid_id in seen_lids:
                    raise PackingError(
                        "manifest_duplicate_item",
                        f"盖号 {lid_id} 在交付清单中出现多对（第 {seen_lids[lid_id]}、{seq} 对）",
                        422,
                        {"item_type": "lid", "item_id": lid_id},
                    )
                if body_id in seen_bodies:
                    raise PackingError(
                        "manifest_duplicate_item",
                        f"器身号 {body_id} 在交付清单中出现多对（第 {seen_bodies[body_id]}、{seq} 对）",
                        422,
                        {"item_type": "body", "item_id": body_id},
                    )
                seen_lids[lid_id] = seq
                seen_bodies[body_id] = seq

            now = utc_now()
            conn.execute(
                "INSERT INTO packing_deliveries (delivery_no, note, created_at) VALUES (?, ?, ?)",
                (delivery_no, note, now),
            )
            conn.executemany(
                """
                INSERT INTO packing_manifest_items
                    (delivery_no, pair_seq, item_type, item_id, partner_id)
                VALUES (?, ?, 'lid', ?, ?)
                """,
                [(delivery_no, seq, lid, body) for seq, (lid, body) in enumerate(cleaned_pairs, 1)],
            )
            conn.executemany(
                """
                INSERT INTO packing_manifest_items
                    (delivery_no, pair_seq, item_type, item_id, partner_id)
                VALUES (?, ?, 'body', ?, ?)
                """,
                [(delivery_no, seq, body, lid) for seq, (lid, body) in enumerate(cleaned_pairs, 1)],
            )
            return self.get_delivery(delivery_no, conn=conn)  # type: ignore[arg-type]

    def list_deliveries(self) -> list[dict]:
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT d.delivery_no, d.note, d.created_at,
                       (SELECT COUNT(*) FROM packing_manifest_items m
                         WHERE m.delivery_no = d.delivery_no AND m.item_type = 'lid') AS pair_count,
                       (SELECT COUNT(*) FROM packing_manifest_items m
                         WHERE m.delivery_no = d.delivery_no AND m.item_type = 'lid') AS lid_count,
                       (SELECT COUNT(*) FROM packing_manifest_items m
                         WHERE m.delivery_no = d.delivery_no AND m.item_type = 'body') AS body_count,
                       (SELECT COUNT(*) FROM packing_boxes b WHERE b.delivery_no = d.delivery_no) AS box_count,
                       (SELECT COUNT(*) FROM packing_boxes b
                         WHERE b.delivery_no = d.delivery_no AND b.status = 'sealed') AS sealed_box_count
                  FROM packing_deliveries d
                 ORDER BY d.created_at DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def get_delivery(self, delivery_no: str, conn: sqlite3.Connection | None = None) -> dict:
        own_read = conn is None
        ctx = self._read() if own_read else _NullCtx(conn)  # type: ignore[arg-type]
        with ctx as c:
            row = c.execute(
                "SELECT * FROM packing_deliveries WHERE delivery_no = ?", (delivery_no,)
            ).fetchone()
            if row is None:
                raise PackingError(
                    "delivery_not_found",
                    f"交付单 {delivery_no!r} 不存在，请先登记交付清单",
                    404,
                    {"delivery_no": delivery_no},
                )
            pairs = [
                {"seq": r["pair_seq"], "lid_id": r["lid_id"], "body_id": r["body_id"]}
                for r in c.execute(
                    """
                    SELECT pair_seq, item_id AS lid_id, partner_id AS body_id
                      FROM packing_manifest_items
                     WHERE delivery_no = ? AND item_type = 'lid'
                     ORDER BY pair_seq
                    """,
                    (delivery_no,),
                )
            ]
            boxes = []
            for brow in c.execute(
                "SELECT * FROM packing_boxes WHERE delivery_no = ? ORDER BY created_at, box_no",
                (delivery_no,),
            ):
                boxes.append(self._box_summary(c, brow))
            return {
                "delivery_no": row["delivery_no"],
                "note": row["note"],
                "created_at": row["created_at"],
                "pair_count": len(pairs),
                "pairs": pairs,
                "boxes": boxes,
            }

    def import_platform_delivery(
        self, platform_delivery_id: str, delivery_no: str | None = None
    ) -> dict:
        """Bridge: turn a delivery produced by the pairing workflow (the
        ``deliveries``/``delivered_pairs`` tables of :mod:`app.store`) into a
        packing delivery whose manifest is exactly that 交付清单 with its
        original lid/body pairing."""
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT delivery_id, batch_id, created_at FROM deliveries WHERE delivery_id = ?",
                (platform_delivery_id,),
            ).fetchone()
            if row is None:
                raise PackingError(
                    "platform_delivery_not_found",
                    f"平台交付单 {platform_delivery_id!r} 不存在（需先走完配套/交付流程）",
                    404,
                    {"delivery_id": platform_delivery_id},
                )
            pair_rows = conn.execute(
                "SELECT lid_id, body_id FROM delivered_pairs WHERE delivery_id = ? ORDER BY lid_id, body_id",
                (platform_delivery_id,),
            ).fetchall()
            pairs = [(r["lid_id"], r["body_id"]) for r in pair_rows]
            if not pairs:
                raise PackingError(
                    "empty_platform_delivery",
                    f"平台交付单 {platform_delivery_id!r} 没有任何已交付套件",
                    409,
                )
            no = delivery_no.strip() if delivery_no else platform_delivery_id
            existing = conn.execute(
                "SELECT 1 FROM packing_deliveries WHERE delivery_no = ?", (no,)
            ).fetchone()
            if existing is not None:
                raise PackingError(
                    "delivery_exists",
                    f"装箱交付单 {no!r} 已存在",
                    409,
                    {"delivery_no": no},
                )
            now = utc_now()
            conn.execute(
                "INSERT INTO packing_deliveries (delivery_no, note, created_at) VALUES (?, ?, ?)",
                (no, f"导入自平台交付单 {platform_delivery_id}", now),
            )
            conn.executemany(
                "INSERT INTO packing_manifest_items "
                "(delivery_no, pair_seq, item_type, item_id, partner_id) VALUES (?, ?, 'lid', ?, ?)",
                [(no, i, lid, body) for i, (lid, body) in enumerate(pairs, 1)],
            )
            conn.executemany(
                "INSERT INTO packing_manifest_items "
                "(delivery_no, pair_seq, item_type, item_id, partner_id) VALUES (?, ?, 'body', ?, ?)",
                [(no, i, body, lid) for i, (lid, body) in enumerate(pairs, 1)],
            )
            return self.get_delivery(no, conn=conn)

    # ------------------------------------------------------------------- scans

    def submit_scan(
        self,
        delivery_no: str,
        box_no: str,
        lids: list[str] | None,
        bodies: list[str] | None,
    ) -> dict:
        """Replace an open box's whole scan record and create a new version."""
        box_no = str(box_no).strip()
        if not box_no:
            raise PackingError("invalid_box_no", "箱号不能为空", 422)
        raw_lids = [str(x) for x in (lids or [])]
        raw_bodies = [str(x) for x in (bodies or [])]
        lid_list = clean_ids(raw_lids)
        body_list = clean_ids(raw_bodies)
        ignored_lid_dupes = len(raw_lids) - len(clean_ids(raw_lids))
        ignored_body_dupes = len(raw_bodies) - len(clean_ids(raw_bodies))

        with self._transaction() as conn:
            self._require_delivery(conn, delivery_no)
            box = conn.execute(
                "SELECT * FROM packing_boxes WHERE delivery_no = ? AND box_no = ?",
                (delivery_no, box_no),
            ).fetchone()
            if box is not None and box["status"] == "sealed":
                raise PackingError(
                    "box_sealed",
                    f"箱 {box_no!r} 已封箱（版本 {box['sealed_version']}），拒绝重扫",
                    409,
                    {
                        "delivery_no": delivery_no,
                        "box_no": box_no,
                        "status": "sealed",
                        "sealed_version": box["sealed_version"],
                    },
                )

            manifest = self._manifest(conn, delivery_no)
            unknown_lids = [x for x in lid_list if x not in manifest["lid_ids"]]
            unknown_bodies = [x for x in body_list if x not in manifest["body_ids"]]
            if unknown_lids or unknown_bodies:
                # Validate before any write: a rejected scan must not replace
                # the box's previous record.
                raise PackingError(
                    "unknown_items",
                    "提交的件号不在交付清单上，整份扫描未被接收",
                    422,
                    {
                        "unknown_lids": unknown_lids,
                        "unknown_bodies": unknown_bodies,
                        "delivery_no": delivery_no,
                    },
                )

            sealed_hits = self._sealed_locations(
                conn, delivery_no, lid_list, body_list
            )
            if sealed_hits:
                raise PackingError(
                    "item_sealed_in_other_box",
                    "提交中包含已封入其他箱的件号，拒绝往别箱录入已封件",
                    409,
                    {
                        "items": [
                            {
                                "item_type": r["item_type"],
                                "item_id": r["item_id"],
                                "sealed_box_no": r["box_no"],
                                "sealed_version": r["version"],
                            }
                            for r in sealed_hits
                        ]
                    },
                )

            now = utc_now()
            if box is None:
                conn.execute(
                    """
                    INSERT INTO packing_boxes
                        (delivery_no, box_no, status, version, created_at, updated_at)
                    VALUES (?, ?, 'open', 0, ?, ?)
                    """,
                    (delivery_no, box_no, now, now),
                )
                version = 1
                previous_version = 0
            else:
                version = box["version"] + 1
                previous_version = box["version"]

            rows = [(delivery_no, box_no, version, "lid", lid, now) for lid in lid_list]
            rows += [(delivery_no, box_no, version, "body", body, now) for body in body_list]
            conn.executemany(
                """
                INSERT INTO packing_scan_items
                    (delivery_no, box_no, version, item_type, item_id, scanned_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.execute(
                "UPDATE packing_boxes SET version = ?, updated_at = ? "
                "WHERE delivery_no = ? AND box_no = ?",
                (version, now, delivery_no, box_no),
            )
            refreshed = conn.execute(
                "SELECT * FROM packing_boxes WHERE delivery_no = ? AND box_no = ?",
                (delivery_no, box_no),
            ).fetchone()
            result = self._box_dict(conn, refreshed)
            result["scan"]["previous_version"] = previous_version
            result["scan"]["replaced"] = previous_version > 0
            result["scan"]["duplicate_entries_ignored"] = (
                ignored_lid_dupes + ignored_body_dupes
            )
            return result

    def get_box(self, delivery_no: str, box_no: str) -> dict:
        with self._read() as conn:
            self._require_delivery(conn, delivery_no)
            row = self._box_row(conn, delivery_no, box_no)
            if row is None:
                raise PackingError(
                    "box_not_found",
                    f"交付单 {delivery_no!r} 下没有箱号 {box_no!r} 的扫描记录",
                    404,
                    {"delivery_no": delivery_no, "box_no": box_no},
                )
            return self._box_dict(conn, row)

    def list_boxes(self, delivery_no: str) -> list[dict]:
        with self._read() as conn:
            self._require_delivery(conn, delivery_no)
            rows = conn.execute(
                "SELECT * FROM packing_boxes WHERE delivery_no = ? ORDER BY created_at, box_no",
                (delivery_no,),
            ).fetchall()
            return [self._box_summary(conn, row) for row in rows]

    def collisions(self, delivery_no: str) -> list[dict]:
        """Every item whose current scan record exists in more than one box."""
        with self._read() as conn:
            self._require_delivery(conn, delivery_no)
            locations = self._current_locations(conn, delivery_no)
            result = []
            for (item_type, item_id), occ in sorted(locations.items()):
                if len(occ) > 1:
                    result.append(
                        {
                            "item_type": item_type,
                            "item_id": item_id,
                            "occurrences": occ,
                            "box_numbers": [o["box_no"] for o in occ],
                        }
                    )
            return result

    # -------------------------------------------------------------------- seal

    def seal_box(self, delivery_no: str, box_no: str, version: int) -> dict:
        with self._transaction() as conn:
            self._require_delivery(conn, delivery_no)
            row = self._box_row(conn, delivery_no, box_no)
            if row is None:
                raise PackingError(
                    "box_not_found",
                    f"交付单 {delivery_no!r} 下没有箱号 {box_no!r} 的扫描记录",
                    404,
                    {"delivery_no": delivery_no, "box_no": box_no},
                )
            if row["status"] == "sealed":
                sealed = self._box_dict(conn, row)
                raise PackingError(
                    "box_already_sealed",
                    f"箱 {box_no!r} 已于 {row['sealed_at']} 封箱（版本 {row['sealed_version']}）",
                    409,
                    {"box": sealed, "packing_list": sealed["packing_list"]},
                )

            if version != row["version"]:
                current = self._box_dict(conn, row)
                raise PackingError(
                    "version_mismatch",
                    f"封箱版本 {version} 与本箱当前扫描版本 {row['version']} 不一致，"
                    "请重新查箱核对后用最新版本封箱",
                    409,
                    {
                        "submitted_version": version,
                        "expected_version": row["version"],
                        "box": current,
                    },
                )

            check = self._build_check(conn, delivery_no, row)
            if not check["sealable"]:
                # Read-only rejection: no UPDATE ran, every box record stays.
                box = self._box_dict(conn, row, check=check)
                raise PackingError(
                    "seal_rejected",
                    "封箱核对未通过：" + "；".join(r["message"] for r in check["blocking_reasons"]),
                    422,
                    {"reasons": check["blocking_reasons"], "box": box},
                )

            now = utc_now()
            conn.execute(
                """
                UPDATE packing_boxes
                   SET status = 'sealed', sealed_at = ?, sealed_version = ?, updated_at = ?
                 WHERE delivery_no = ? AND box_no = ?
                """,
                (now, version, now, delivery_no, box_no),
            )
            refreshed = self._box_row(conn, delivery_no, box_no)
            assert refreshed is not None
            return self._box_dict(conn, refreshed)

    def packing_list(self, delivery_no: str, box_no: str) -> dict:
        with self._read() as conn:
            self._require_delivery(conn, delivery_no)
            row = self._box_row(conn, delivery_no, box_no)
            if row is None:
                raise PackingError(
                    "box_not_found",
                    f"交付单 {delivery_no!r} 下没有箱号 {box_no!r}",
                    404,
                    {"delivery_no": delivery_no, "box_no": box_no},
                )
            if row["status"] != "sealed":
                raise PackingError(
                    "box_not_sealed",
                    f"箱 {box_no!r} 尚未封箱，封好后才可查收实装清单",
                    409,
                    {"box": self._box_dict(conn, row)},
                )
            return self._packing_list_dict(conn, row)

    # ------------------------------------------------------------------ helpers

    def _require_delivery(self, conn: sqlite3.Connection, delivery_no: str) -> None:
        exists = conn.execute(
            "SELECT 1 FROM packing_deliveries WHERE delivery_no = ?", (delivery_no,)
        ).fetchone()
        if exists is None:
            raise PackingError(
                "delivery_not_found",
                f"交付单 {delivery_no!r} 不存在，请先登记交付清单",
                404,
                {"delivery_no": delivery_no},
            )

    def _box_row(self, conn: sqlite3.Connection, delivery_no: str, box_no: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM packing_boxes WHERE delivery_no = ? AND box_no = ?",
            (delivery_no, box_no),
        ).fetchone()

    def _manifest(self, conn: sqlite3.Connection, delivery_no: str) -> dict:
        rows = conn.execute(
            """
            SELECT pair_seq, item_type, item_id, partner_id
              FROM packing_manifest_items WHERE delivery_no = ?
             ORDER BY pair_seq, item_type
            """,
            (delivery_no,),
        ).fetchall()
        lid_ids = {r["item_id"] for r in rows if r["item_type"] == "lid"}
        body_ids = {r["item_id"] for r in rows if r["item_type"] == "body"}
        lid_partner = {
            r["item_id"]: r["partner_id"] for r in rows if r["item_type"] == "lid"
        }
        body_partner = {
            r["item_id"]: r["partner_id"] for r in rows if r["item_type"] == "body"
        }
        pairs = [
            {
                "seq": r["pair_seq"],
                "lid_id": r["item_id"],
                "body_id": r["partner_id"],
            }
            for r in rows
            if r["item_type"] == "lid"
        ]
        return {
            "lid_ids": lid_ids,
            "body_ids": body_ids,
            "lid_partner": lid_partner,
            "body_partner": body_partner,
            "pairs": sorted(pairs, key=lambda p: p["seq"]),
        }

    def _current_items(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, list[str]]:
        items = conn.execute(
            """
            SELECT item_type, item_id FROM packing_scan_items
             WHERE delivery_no = ? AND box_no = ? AND version = ?
             ORDER BY item_type, item_id
            """,
            (row["delivery_no"], row["box_no"], row["version"]),
        ).fetchall()
        return {
            "lids": [r["item_id"] for r in items if r["item_type"] == "lid"],
            "bodies": [r["item_id"] for r in items if r["item_type"] == "body"],
        }

    def _current_locations(
        self, conn: sqlite3.Connection, delivery_no: str
    ) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """Map every currently-scanned item key to all boxes holding it."""
        rows = conn.execute(
            """
            SELECT si.item_type AS item_type, si.item_id AS item_id,
                   b.box_no AS box_no, b.status AS status, b.version AS version
              FROM packing_scan_items si
              JOIN packing_boxes b
                ON b.delivery_no = si.delivery_no
               AND b.box_no = si.box_no
               AND b.version = si.version
             WHERE si.delivery_no = ?
             ORDER BY b.box_no, si.item_type, si.item_id
            """,
            (delivery_no,),
        ).fetchall()
        locations: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in rows:
            key = (r["item_type"], r["item_id"])
            locations.setdefault(key, []).append(
                {"box_no": r["box_no"], "status": r["status"], "version": r["version"]}
            )
        return locations

    def _sealed_locations(
        self,
        conn: sqlite3.Connection,
        delivery_no: str,
        lid_list: list[str],
        body_list: list[str],
    ) -> list[sqlite3.Row]:
        if not lid_list and not body_list:
            return []
        clauses: list[str] = []
        # Placeholder order in the SQL below: delivery_no first, then the
        # lid IN-list, then the body IN-list.
        params: list[Any] = [delivery_no]
        if lid_list:
            clauses.append("(si.item_type = 'lid' AND si.item_id IN (%s))"
                           % ",".join("?" * len(lid_list)))
            params.extend(lid_list)
        if body_list:
            clauses.append("(si.item_type = 'body' AND si.item_id IN (%s))"
                           % ",".join("?" * len(body_list)))
            params.extend(body_list)
        sql = f"""
            SELECT si.item_type AS item_type, si.item_id AS item_id,
                   b.box_no AS box_no, b.version AS version
              FROM packing_scan_items si
              JOIN packing_boxes b
                ON b.delivery_no = si.delivery_no
               AND b.box_no = si.box_no
               AND b.version = si.version
             WHERE b.status = 'sealed' AND si.delivery_no = ?
               AND ({' OR '.join(clauses)})
        """
        return conn.execute(sql, params).fetchall()

    def _build_check(
        self, conn: sqlite3.Connection, delivery_no: str, row: sqlite3.Row
    ) -> dict[str, Any]:
        manifest = self._manifest(conn, delivery_no)
        current = self._current_items(conn, row)
        lid_here = set(current["lids"])
        body_here = set(current["bodies"])
        locations = self._current_locations(conn, delivery_no)
        box_no = row["box_no"]

        complete_pairs = [
            {"lid_id": p["lid_id"], "body_id": p["body_id"]}
            for p in manifest["pairs"]
            if p["lid_id"] in lid_here and p["body_id"] in body_here
        ]

        missing_partners: list[dict[str, Any]] = []
        duplicated_items: list[dict[str, Any]] = []
        reasons: list[dict[str, Any]] = []

        scanned_keys: list[tuple[str, str]] = (
            [("lid", x) for x in current["lids"]] + [("body", x) for x in current["bodies"]]
        )
        for item_type, item_id in scanned_keys:
            if item_type == "lid":
                partner_id = manifest["lid_partner"].get(item_id)
                partner_type = "body"
            else:
                partner_id = manifest["body_partner"].get(item_id)
                partner_type = "lid"
            if partner_id is None:
                # Cannot happen: scan validation only accepts manifest items.
                continue
            partner_key = (partner_type, partner_id)
            partner_here = (
                partner_id in body_here if partner_type == "body" else partner_id in lid_here
            )
            if not partner_here:
                partner_locs = locations.get(partner_key, [])
                entry = {
                    "code": "partner_not_in_same_box",
                    "owner": {"item_type": item_type, "item_id": item_id},
                    "missing_item": {"item_type": partner_type, "item_id": partner_id},
                    "partner_scanned_anywhere": bool(partner_locs),
                    "partner_scanned_in_boxes": partner_locs,
                }
                missing_partners.append(entry)
                where = (
                    "、".join(
                        f"{loc['box_no']}（{loc['status']} v{loc['version']}）"
                        for loc in partner_locs
                    )
                    if partner_locs
                    else "尚未在任何箱扫描"
                )
                reasons.append(
                    {
                        "code": "partner_separated",
                        "message": (
                            f"本箱{TYPE_CN[item_type]}号 {item_id} 的原配件 "
                            f"{TYPE_CN[partner_type]}号 {partner_id} 不在本箱（{where}）"
                        ),
                        "details": entry,
                    }
                )

            own_locs = locations.get((item_type, item_id), [])
            other_locs = [loc for loc in own_locs if loc["box_no"] != box_no]
            if other_locs:
                entry = {
                    "item": {"item_type": item_type, "item_id": item_id},
                    "boxes": own_locs,
                    "other_boxes": [loc["box_no"] for loc in other_locs],
                }
                duplicated_items.append(entry)
                reasons.append(
                    {
                        "code": "cross_box_duplicate",
                        "message": (
                            f"{TYPE_CN[item_type]}号 {item_id} 在别箱重复扫描："
                            f"{', '.join(loc['box_no'] for loc in other_locs)}"
                        ),
                        "details": entry,
                    }
                )

        if row["version"] == 0 or not scanned_keys:
            reasons.insert(
                0,
                {
                    "code": "box_empty",
                    "message": "本箱还没有扫描任何盖号/器身号，至少需要一套完整原配件才能封箱",
                    "details": {"box_no": box_no},
                },
            )
        elif not complete_pairs and not missing_partners:
            reasons.append(
                {
                    "code": "no_complete_set",
                    "message": "本箱没有任何一套盖与原器身同箱的完整套",
                    "details": {"box_no": box_no},
                }
            )

        # Stable ordering for clients and tests.
        reasons.sort(key=lambda r: (r["code"], json_dumps(r.get("details", {}))))
        missing_partners.sort(
            key=lambda e: (e["owner"]["item_type"], e["owner"]["item_id"])
        )
        duplicated_items.sort(key=lambda e: (e["item"]["item_type"], e["item"]["item_id"]))

        return {
            "complete_sets": len(complete_pairs),
            "complete_pairs": complete_pairs,
            "scanned_item_count": len(scanned_keys),
            "missing_partners": missing_partners,
            "duplicated_items": duplicated_items,
            "blocking_reasons": reasons,
            "sealable": not reasons,
        }

    def _packing_list_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        version = row["sealed_version"] or row["version"]
        items = conn.execute(
            """
            SELECT item_type, item_id FROM packing_scan_items
             WHERE delivery_no = ? AND box_no = ? AND version = ?
             ORDER BY item_type, item_id
            """,
            (row["delivery_no"], row["box_no"], version),
        ).fetchall()
        lids = [r["item_id"] for r in items if r["item_type"] == "lid"]
        bodies = [r["item_id"] for r in items if r["item_type"] == "body"]
        manifest = self._manifest(conn, row["delivery_no"])
        lid_set, body_set = set(lids), set(bodies)
        pairs = [
            {"lid_id": p["lid_id"], "body_id": p["body_id"]}
            for p in manifest["pairs"]
            if p["lid_id"] in lid_set and p["body_id"] in body_set
        ]
        return {
            "delivery_no": row["delivery_no"],
            "box_no": row["box_no"],
            "status": "sealed",
            "version": version,
            "sealed_at": row["sealed_at"],
            "lids": lids,
            "bodies": bodies,
            "pairs": pairs,
            "kit_count": len(pairs),
        }

    def _box_dict(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        check: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        current = self._current_items(conn, row)
        if check is None and row["status"] == "open":
            check = self._build_check(conn, row["delivery_no"], row)
        elif check is None:
            # Sealed box: report the check of the sealed snapshot too.
            check = self._build_check(conn, row["delivery_no"], row)
        latest_scan = conn.execute(
            """
            SELECT MAX(scanned_at) AS at FROM packing_scan_items
             WHERE delivery_no = ? AND box_no = ? AND version = ?
            """,
            (row["delivery_no"], row["box_no"], row["version"]),
        ).fetchone()
        packing_list = self._packing_list_dict(conn, row) if row["status"] == "sealed" else None
        return {
            "delivery_no": row["delivery_no"],
            "box_no": row["box_no"],
            "status": row["status"],
            "version": row["version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "scanned_at": latest_scan["at"] if latest_scan else None,
            "sealed_at": row["sealed_at"],
            "sealed_version": row["sealed_version"],
            "scan": {
                "lids": current["lids"],
                "bodies": current["bodies"],
                "lid_count": len(current["lids"]),
                "body_count": len(current["bodies"]),
            },
            "check": check,
            "packing_list": packing_list,
        }

    def _box_summary(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        full = self._box_dict(conn, row)
        return {
            "delivery_no": row["delivery_no"],
            "box_no": row["box_no"],
            "status": row["status"],
            "version": row["version"],
            "lid_count": full["scan"]["lid_count"],
            "body_count": full["scan"]["body_count"],
            "complete_sets": full["check"]["complete_sets"],
            "missing_partner_count": len(full["check"]["missing_partners"]),
            "duplicate_item_count": len(full["check"]["duplicated_items"]),
            "sealable": full["check"]["sealable"],
            "sealed_version": row["sealed_version"],
            "sealed_at": row["sealed_at"],
        }


class _NullCtx:
    """Context manager that yields an existing connection (no transaction)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, *_exc: object) -> None:
        return None


def json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)
