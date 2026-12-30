"""SQLite database layer with safe migrations for Intelligent Auto-Categorization."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


DEFAULT_DB_PATH = os.environ.get(
    "IFS_DB_PATH",
    str(Path(__file__).resolve().parent.parent / ".filesystem-data" / "ifs_categories.db"),
)


def make_file_id(file_path: str) -> str:
    """Create a deterministic, URL-safe ID for an authorized file path."""
    return hashlib.sha256(file_path.encode("utf-8")).hexdigest()[:24]


class CategoryDatabase:
    """Thread-safe SQLite store for categories, file classifications, feedback, and settings."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH, config_path: Optional[str] = None) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.config_path = config_path or str(Path(__file__).resolve().parent / "categories_config.json")
        self._init_schema()
        self._seed_from_config()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS categories (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    parent_id TEXT NULL REFERENCES categories(id) ON DELETE CASCADE,
                    description TEXT NOT NULL DEFAULT '',
                    is_system INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_categories_name_parent
                    ON categories(LOWER(name), COALESCE(parent_id, ''));

                CREATE TABLE IF NOT EXISTS file_categories (
                    file_id TEXT PRIMARY KEY,
                    original_filename TEXT NOT NULL,
                    file_path TEXT NOT NULL UNIQUE,
                    file_extension TEXT NOT NULL DEFAULT '',
                    file_size INTEGER NOT NULL DEFAULT 0,
                    content_hash TEXT NOT NULL DEFAULT '',
                    privacy_mode TEXT NOT NULL DEFAULT 'smart',
                    category_id TEXT NOT NULL DEFAULT 'others-uncategorized',
                    category TEXT NOT NULL DEFAULT 'Others',
                    subcategory TEXT NOT NULL DEFAULT 'Uncategorized',
                    similarity_score REAL NOT NULL DEFAULT 0.0,
                    score_margin REAL NOT NULL DEFAULT 0.0,
                    top_suggestions_json TEXT NOT NULL DEFAULT '[]',
                    classification_status TEXT NOT NULL DEFAULT 'uncategorized',
                    sensitive_flag INTEGER NOT NULL DEFAULT 0,
                    sensitive_types_json TEXT NOT NULL DEFAULT '[]',
                    sensitive_approved INTEGER NOT NULL DEFAULT 0,
                    user_correction_flag INTEGER NOT NULL DEFAULT 0,
                    last_modified_ts REAL NOT NULL DEFAULT 0.0,
                    last_classification_ts REAL NOT NULL DEFAULT 0.0,
                    model_version TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_file_categories_cat
                    ON file_categories(category_id);
                CREATE INDEX IF NOT EXISTS idx_file_categories_status
                    ON file_categories(classification_status);

                CREATE TABLE IF NOT EXISTS user_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id TEXT NOT NULL,
                    original_category TEXT NOT NULL DEFAULT '',
                    corrected_category TEXT NOT NULL,
                    corrected_subcategory TEXT NOT NULL DEFAULT '',
                    embedding_blob BLOB NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            current_v = row["v"] if row and row["v"] is not None else 0
            if current_v < 1:
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (1, time.time()),
                )

    def _seed_from_config(self) -> None:
        if not os.path.exists(self.config_path):
            return
        with open(self.config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        now = time.time()
        with self._connect() as conn:
            # Seed default settings only if missing (preserve user overrides)
            thresholds = cfg.get("thresholds", {})
            defaults = {
                "privacy_mode": "smart",
                "personalization_enabled": "0",
                "auto_threshold": str(thresholds.get("auto_threshold", 0.65)),
                "margin_threshold": str(thresholds.get("margin_threshold", 0.10)),
                "review_threshold": str(thresholds.get("review_threshold", 0.40)),
                "model_name": str(cfg.get("model_name", "all-MiniLM-L6-v2")),
                "model_version": str(cfg.get("model_version", "all-MiniLM-L6-v2-v1")),
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                    (k, v),
                )

            # Seed categories/subcategories if not already present
            for cat in cfg.get("categories", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO categories (id, name, parent_id, description, is_system, created_at, updated_at)
                    VALUES (?, ?, NULL, ?, 1, ?, ?)
                    """,
                    (cat["id"], cat["name"], cat.get("description", ""), now, now),
                )
                for sub in cat.get("subcategories", []):
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO categories (id, name, parent_id, description, is_system, created_at, updated_at)
                        VALUES (?, ?, ?, ?, 1, ?, ?)
                        """,
                        (sub["id"], sub["name"], cat["id"], sub.get("description", ""), now, now),
                    )

    # ------------------------------------------------------------------ Settings
    def get_settings(self) -> Dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
        raw = {r["key"]: r["value"] for r in rows}
        return {
            "privacy_mode": raw.get("privacy_mode", "smart"),
            "personalization_enabled": raw.get("personalization_enabled", "0") == "1",
            "auto_threshold": float(raw.get("auto_threshold", 0.65)),
            "margin_threshold": float(raw.get("margin_threshold", 0.10)),
            "review_threshold": float(raw.get("review_threshold", 0.40)),
            "model_name": raw.get("model_name", "all-MiniLM-L6-v2"),
            "model_version": raw.get("model_version", "all-MiniLM-L6-v2-v1"),
        }

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "privacy_mode",
            "personalization_enabled",
            "auto_threshold",
            "margin_threshold",
            "review_threshold",
        }
        with self._connect() as conn:
            for k, v in updates.items():
                if k not in allowed:
                    continue
                if k == "privacy_mode" and v not in ("restricted", "metadata_only", "smart"):
                    raise ValueError(f"Invalid privacy_mode: {v}")
                if k == "personalization_enabled":
                    val = "1" if bool(v) and str(v).lower() not in ("0", "false") else "0"
                else:
                    val = str(v)
                conn.execute(
                    "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, val),
                )
        return self.get_settings()

    # ------------------------------------------------------------------ Categories
    def list_categories(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            cats = conn.execute(
                "SELECT * FROM categories ORDER BY is_system DESC, name ASC"
            ).fetchall()
            counts = conn.execute(
                "SELECT category_id, COUNT(*) AS cnt FROM file_categories GROUP BY category_id"
            ).fetchall()
        count_map = {r["category_id"]: r["cnt"] for r in counts}
        out = []
        for r in cats:
            d = dict(r)
            d["file_count"] = count_map.get(d["id"], 0)
            out.append(d)
        return out

    def get_category(self, cat_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
        return dict(row) if row else None

    def create_category(
        self, name: str, description: str = "", parent_id: Optional[str] = None
    ) -> Dict[str, Any]:
        clean = name.strip()
        if not clean:
            raise ValueError("Category name cannot be empty")
        now = time.time()
        slug = "".join(c.lower() if c.isalnum() else "-" for c in clean).strip("-") or "cat"
        cat_id = f"{parent_id}-{slug}" if parent_id else f"custom-{slug}"
        with self._connect() as conn:
            if parent_id:
                parent = conn.execute("SELECT id FROM categories WHERE id = ?", (parent_id,)).fetchone()
                if not parent:
                    raise ValueError(f"Parent category '{parent_id}' does not exist")
            # Ensure unique ID if slug collides
            existing = conn.execute("SELECT id FROM categories WHERE id = ?", (cat_id,)).fetchone()
            if existing:
                cat_id = f"{cat_id}-{int(now) % 10000}"
            conn.execute(
                """
                INSERT INTO categories (id, name, parent_id, description, is_system, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (cat_id, clean, parent_id, description.strip(), now, now),
            )
            row = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
        return dict(row)

    def update_category(
        self, cat_id: str, name: Optional[str] = None, description: Optional[str] = None
    ) -> Dict[str, Any]:
        now = time.time()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
            if not row:
                raise KeyError(f"Category '{cat_id}' not found")
            new_name = name.strip() if name is not None else row["name"]
            if not new_name:
                raise ValueError("Category name cannot be empty")
            new_desc = description.strip() if description is not None else row["description"]
            conn.execute(
                "UPDATE categories SET name = ?, description = ?, updated_at = ? WHERE id = ?",
                (new_name, new_desc, now, cat_id),
            )
            # Keep file_categories display names in sync
            if row["parent_id"] is None:
                conn.execute(
                    "UPDATE file_categories SET category = ? WHERE category_id IN "
                    "(SELECT id FROM categories WHERE parent_id = ?) OR category_id = ?",
                    (new_name, cat_id, cat_id),
                )
            else:
                conn.execute(
                    "UPDATE file_categories SET subcategory = ? WHERE category_id = ?",
                    (new_name, cat_id),
                )
            updated = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
        return dict(updated)

    def delete_category(self, cat_id: str) -> None:
        if cat_id in ("others", "others-uncategorized"):
            raise ValueError("Cannot delete the default Uncategorized category")
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
            if not row:
                raise KeyError(f"Category '{cat_id}' not found")
            # Reassign affected files to Others / Uncategorized without touching original files
            sub_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM categories WHERE parent_id = ?", (cat_id,)
                ).fetchall()
            ]
            affected_ids = [cat_id] + sub_ids
            placeholders = ",".join("?" for _ in affected_ids)
            conn.execute(
                f"""
                UPDATE file_categories
                SET category_id = 'others-uncategorized',
                    category = 'Others',
                    subcategory = 'Uncategorized',
                    classification_status = 'uncategorized'
                WHERE category_id IN ({placeholders})
                """,
                affected_ids,
            )
            conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))

    # ------------------------------------------------------------------ Files
    def get_file(self, file_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM file_categories WHERE file_id = ?", (file_id,)).fetchone()
        return self._row_to_file(row) if row else None

    def get_file_by_path(self, file_path: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM file_categories WHERE file_path = ?", (file_path,)).fetchone()
        return self._row_to_file(row) if row else None

    def upsert_file_classification(self, record: Dict[str, Any]) -> Dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO file_categories (
                    file_id, original_filename, file_path, file_extension, file_size,
                    content_hash, privacy_mode, category_id, category, subcategory,
                    similarity_score, score_margin, top_suggestions_json,
                    classification_status, sensitive_flag, sensitive_types_json,
                    sensitive_approved, user_correction_flag, last_modified_ts,
                    last_classification_ts, model_version, error_message
                ) VALUES (
                    :file_id, :original_filename, :file_path, :file_extension, :file_size,
                    :content_hash, :privacy_mode, :category_id, :category, :subcategory,
                    :similarity_score, :score_margin, :top_suggestions_json,
                    :classification_status, :sensitive_flag, :sensitive_types_json,
                    :sensitive_approved, :user_correction_flag, :last_modified_ts,
                    :last_classification_ts, :model_version, :error_message
                )
                ON CONFLICT(file_path) DO UPDATE SET
                    file_id = excluded.file_id,
                    original_filename = excluded.original_filename,
                    file_extension = excluded.file_extension,
                    file_size = excluded.file_size,
                    content_hash = excluded.content_hash,
                    privacy_mode = excluded.privacy_mode,
                    category_id = excluded.category_id,
                    category = excluded.category,
                    subcategory = excluded.subcategory,
                    similarity_score = excluded.similarity_score,
                    score_margin = excluded.score_margin,
                    top_suggestions_json = excluded.top_suggestions_json,
                    classification_status = excluded.classification_status,
                    sensitive_flag = excluded.sensitive_flag,
                    sensitive_types_json = excluded.sensitive_types_json,
                    sensitive_approved = excluded.sensitive_approved,
                    user_correction_flag = excluded.user_correction_flag,
                    last_modified_ts = excluded.last_modified_ts,
                    last_classification_ts = excluded.last_classification_ts,
                    model_version = excluded.model_version,
                    error_message = excluded.error_message
                """,
                record,
            )
            row = conn.execute(
                "SELECT * FROM file_categories WHERE file_path = ?", (record["file_path"],)
            ).fetchone()
        return self._row_to_file(row)

    def delete_file_by_path(self, file_path: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM file_categories WHERE file_path = ?", (file_path,))

    def move_file_path(self, old_path: str, new_path: str, new_name: Optional[str] = None) -> None:
        new_id = make_file_id(new_path)
        filename = new_name or os.path.basename(new_path)
        ext = Path(filename).suffix.lower()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE file_categories
                SET file_id = ?, file_path = ?, original_filename = ?, file_extension = ?
                WHERE file_path = ?
                """,
                (new_id, new_path, filename, ext, old_path),
            )

    def list_files(
        self,
        category_id: Optional[str] = None,
        status: Optional[str] = None,
        sensitive_only: bool = False,
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM file_categories WHERE 1=1"
        params: List[Any] = []
        if category_id:
            # Match either the subcategory directly or any subcategory under a parent category
            query += " AND (category_id = ? OR category_id IN (SELECT id FROM categories WHERE parent_id = ?))"
            params.extend([category_id, category_id])
        if status:
            query += " AND classification_status = ?"
            params.append(status)
        if sensitive_only:
            query += " AND sensitive_flag = 1 AND sensitive_approved = 0"
        query += " ORDER BY last_classification_ts DESC, original_filename ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_file(r) for r in rows]

    # ------------------------------------------------------------------ Feedback & Personalization
    def save_feedback(
        self,
        file_id: str,
        original_category: str,
        corrected_category: str,
        corrected_subcategory: str,
        embedding_bytes: Optional[bytes] = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_feedback (
                    file_id, original_category, corrected_category,
                    corrected_subcategory, embedding_blob, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    file_id,
                    original_category,
                    corrected_category,
                    corrected_subcategory,
                    embedding_bytes,
                    time.time(),
                ),
            )

    def get_feedback_embeddings(self) -> List[Tuple[str, str, bytes]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT corrected_category, corrected_subcategory, embedding_blob
                FROM user_feedback
                WHERE embedding_blob IS NOT NULL
                """
            ).fetchall()
        return [(r["corrected_category"], r["corrected_subcategory"], r["embedding_blob"]) for r in rows]

    def clear_personalization_history(self) -> int:
        with self._connect() as conn:
            cur = conn.execute("UPDATE user_feedback SET embedding_blob = NULL WHERE embedding_blob IS NOT NULL")
            return cur.rowcount

    @staticmethod
    def _row_to_file(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["top_suggestions"] = json.loads(d.pop("top_suggestions_json", "[]") or "[]")
        d["sensitive_types"] = json.loads(d.pop("sensitive_types_json", "[]") or "[]")
        d["sensitive_flag"] = bool(d["sensitive_flag"])
        d["sensitive_approved"] = bool(d["sensitive_approved"])
        d["user_correction_flag"] = bool(d["user_correction_flag"])
        return d
