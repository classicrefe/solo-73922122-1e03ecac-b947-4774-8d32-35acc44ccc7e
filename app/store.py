"""SQLite persistence and transactional domain operations."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from .links import (
    ACTIVE,
    NOT_ON_CHAIN,
    PAGE_MISSING,
    RETIRED,
    ChainRelease,
    build_page_map,
    trace_link,
)
from .models import CopySubmission, LinkRequest, ModelDeclaration, PublishPlan
from .resolver import (
    Resolution,
    resolve_language,
    unresolved_languages,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
    key                TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    required_languages TEXT NOT NULL,
    page_params        TEXT NOT NULL,
    enabled            INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    enabled_at         TEXT
);

CREATE TABLE IF NOT EXISTS releases (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    note           TEXT,
    pages          TEXT NOT NULL,
    fallback_order TEXT NOT NULL,
    copy           TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('draft', 'published')),
    active         INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0, 1)),
    created_at     TEXT NOT NULL,
    published_at   TEXT,
    parent_id      INTEGER REFERENCES releases(id),
    page_map       TEXT,
    page_map_base  INTEGER REFERENCES releases(id)
);

CREATE UNIQUE INDEX IF NOT EXISTS releases_one_active
    ON releases(active) WHERE active = 1;

CREATE TABLE IF NOT EXISTS links (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_release_id  INTEGER NOT NULL REFERENCES releases(id),
    page               TEXT NOT NULL,
    note               TEXT,
    created_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS links_origin ON links(origin_release_id);
"""

# Columns added after the first schema version.  Databases created by older
# builds lack them; ALTER TABLE ADD COLUMN fills every existing row with NULL,
# which is exactly the "legacy release without chain records" state: each such
# release is treated as an independent chain root.
_ADDED_COLUMNS = (
    ("releases", "parent_id", "INTEGER REFERENCES releases(id)"),
    ("releases", "page_map", "TEXT"),
    ("releases", "page_map_base", "INTEGER REFERENCES releases(id)"),
)


class NotFound(LookupError):
    """The requested model or release does not exist."""


class Conflict(RuntimeError):
    """A state change would break the serving guarantee."""

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.details = details or {}


class Unserviceable(Conflict):
    """Copy cannot serve one or more languages of a model."""

    def __init__(self, message: str, details: dict[str, Any]):
        super().__init__(message, details)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class ModelRecord:
    key: str
    name: str
    required_languages: tuple[str, ...]
    page_params: dict[str, tuple[str, ...]]
    enabled: bool
    created_at: str
    updated_at: str
    enabled_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "required_languages": list(self.required_languages),
            "page_params": {
                page: list(params) for page, params in self.page_params.items()
            },
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "enabled_at": self.enabled_at,
        }


@dataclass(frozen=True)
class ReleaseRecord:
    id: int
    note: str | None
    pages: tuple[str, ...]
    fallback_order: dict[str, tuple[str, ...]]
    copy: dict[str, dict[str, str]]
    status: str
    active: bool
    created_at: str
    published_at: str | None
    parent_id: int | None = None
    page_map: dict[str, str | None] | None = None
    page_map_base: int | None = None

    def as_dict(self, *, include_copy: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "note": self.note,
            "pages": list(self.pages),
            "fallback_order": {
                lang: list(candidates)
                for lang, candidates in self.fallback_order.items()
            },
            "status": self.status,
            "active": self.active,
            "created_at": self.created_at,
            "published_at": self.published_at,
            "parent_id": self.parent_id,
            "page_map": self.page_map,
            "page_map_base": self.page_map_base,
        }
        if include_copy:
            data["copy"] = self.copy
        return data


@dataclass(frozen=True)
class LinkRecord:
    """A fixed page link minted against one active release."""

    id: int
    origin_release_id: int
    page: str
    note: str | None
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "origin_release_id": self.origin_release_id,
            "page": self.page,
            "note": self.note,
            "created_at": self.created_at,
            "url_path": f"/api/links/{self.id}/resolve",
        }


class Store:
    """File-backed SQLite store.

    Every operation runs under a process-wide lock *and* an immediate SQLite
    transaction, so validation and the write it guards are one atomic step
    across threads and processes.  This is what keeps the invariant "every
    enabled model's required languages are servable by the active release"
    true under concurrent enable/publish calls.
    """

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._memory_conn: sqlite3.Connection | None = None
        if self.path == ":memory:":
            # Every connection to ":memory:" is a distinct database, so the
            # in-memory mode shares a single connection guarded by the lock.
            self._memory_conn = self._open_connection()
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None

    # ------------------------------------------------------------------ infra
    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path, timeout=30, isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            yield self._memory_conn
            return
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        existing = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(releases)").fetchall()
        }
        for table, column, declaration in _ADDED_COLUMNS:
            if column not in existing:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {declaration}"
                )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._connect() as conn:
            if self._memory_conn is None:
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("BEGIN")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")

    # ------------------------------------------------------------------ models
    def _model_from_row(self, row: sqlite3.Row) -> ModelRecord:
        page_params = json.loads(row["page_params"])
        return ModelRecord(
            key=row["key"],
            name=row["name"],
            required_languages=tuple(json.loads(row["required_languages"])),
            page_params={
                page: tuple(params) for page, params in page_params.items()
            },
            enabled=bool(row["enabled"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            enabled_at=row["enabled_at"],
        )

    def _release_from_row(self, row: sqlite3.Row) -> ReleaseRecord:
        fallback = json.loads(row["fallback_order"])
        return ReleaseRecord(
            id=row["id"],
            note=row["note"],
            pages=tuple(json.loads(row["pages"])),
            fallback_order={
                lang: tuple(candidates) for lang, candidates in fallback.items()
            },
            copy=json.loads(row["copy"]),
            status=row["status"],
            active=bool(row["active"]),
            created_at=row["created_at"],
            published_at=row["published_at"],
            parent_id=row["parent_id"],
            page_map=json.loads(row["page_map"]) if row["page_map"] is not None else None,
            page_map_base=row["page_map_base"],
        )

    def _get_model(self, conn: sqlite3.Connection, key: str) -> ModelRecord:
        row = conn.execute(
            "SELECT * FROM models WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            raise NotFound(f"model {key!r} not found")
        return self._model_from_row(row)

    def list_models(self) -> list[ModelRecord]:
        with self._snapshot() as conn:
            rows = conn.execute("SELECT * FROM models ORDER BY key").fetchall()
        return [self._model_from_row(row) for row in rows]

    def get_model(self, key: str) -> ModelRecord:
        with self._snapshot() as conn:
            return self._get_model(conn, key)

    def upsert_model(
        self, declaration: ModelDeclaration
    ) -> tuple[ModelRecord, bool]:
        """Create or replace a declaration without breaking an enabled model.

        Returns ``(record, created)``.  Replacing an *enabled* model is only
        allowed if the active release still serves every declared language
        with the new page/parameter contract; otherwise nothing changes.
        """
        payload = declaration.model_dump()
        languages_json = _dumps(payload["required_languages"])
        params_json = _dumps(payload["page_params"])
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM models WHERE key = ?", (declaration.key,)
            ).fetchone()
            now = _now()
            if existing is None:
                conn.execute(
                    """INSERT INTO models
                       (key, name, required_languages, page_params, enabled,
                        created_at, updated_at, enabled_at)
                       VALUES (?, ?, ?, ?, 0, ?, ?, NULL)""",
                    (declaration.key, declaration.name, languages_json,
                     params_json, now, now),
                )
                record = self._get_model(conn, declaration.key)
                return record, True

            current = self._model_from_row(existing)
            if current.enabled:
                active = self._active_release(conn)
                if active is None:
                    failures = [
                        {
                            "requested_language": language,
                            "language": None,
                            "fallback_used": False,
                            "candidates": [],
                            "reason": "当前没有生效的发布版",
                        }
                        for language in declaration.required_languages
                    ]
                    raise Unserviceable(
                        f"机型 {declaration.key} 已启用，但当前没有生效的发布版，"
                        "无法按新申报校验文案；请先发布文案或停用机型",
                        {"model": declaration.key, "languages": failures},
                    )
                self._assert_model_servable(
                    languages=declaration.required_languages,
                    page_params=declaration.page_params,
                    release=active,
                    model_key=declaration.key,
                    context="修改已启用机型的申报",
                )
            conn.execute(
                """UPDATE models
                   SET name = ?, required_languages = ?, page_params = ?,
                       updated_at = ?
                   WHERE key = ?""",
                (declaration.name, languages_json, params_json, now,
                 declaration.key),
            )
            record = self._get_model(conn, declaration.key)
            return record, False

    def delete_model(self, key: str) -> None:
        with self._transaction() as conn:
            record = self._get_model(conn, key)
            if record.enabled:
                raise Conflict(
                    f"机型 {key} 仍在启用中，请先停用再删除",
                    {"model": key},
                )
            conn.execute("DELETE FROM models WHERE key = ?", (key,))

    # ---------------------------------------------------------------- releases
    def _get_release(self, conn: sqlite3.Connection, release_id: int) -> ReleaseRecord:
        row = conn.execute(
            "SELECT * FROM releases WHERE id = ?", (release_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"release {release_id} not found")
        return self._release_from_row(row)

    def _active_release(self, conn: sqlite3.Connection) -> ReleaseRecord | None:
        row = conn.execute(
            "SELECT * FROM releases WHERE active = 1"
        ).fetchone()
        return None if row is None else self._release_from_row(row)

    def active_release(self) -> ReleaseRecord | None:
        with self._snapshot() as conn:
            return self._active_release(conn)

    def list_releases(self) -> list[ReleaseRecord]:
        with self._snapshot() as conn:
            rows = conn.execute("SELECT * FROM releases ORDER BY id").fetchall()
        return [self._release_from_row(row) for row in rows]

    def get_release(self, release_id: int) -> ReleaseRecord:
        with self._snapshot() as conn:
            return self._get_release(conn, release_id)

    def create_release(self, submission: CopySubmission) -> tuple[ReleaseRecord, dict]:
        payload = submission.model_dump()
        with self._transaction() as conn:
            cursor = conn.execute(
                """INSERT INTO releases
                   (note, pages, fallback_order, copy, status, active,
                    created_at, published_at)
                   VALUES (?, ?, ?, ?, 'draft', 0, ?, NULL)""",
                (
                    payload["note"],
                    _dumps(payload["pages"]),
                    _dumps(payload["fallback_order"]),
                    _dumps(payload["copy_text"]),
                    _now(),
                ),
            )
            release = self._get_release(conn, int(cursor.lastrowid))
            preview = self.draft_preview(conn, release)
        return release, preview

    def update_release(
        self, release_id: int, submission: CopySubmission
    ) -> tuple[ReleaseRecord, dict]:
        payload = submission.model_dump()
        with self._transaction() as conn:
            release = self._get_release(conn, release_id)
            if release.status != "draft":
                raise Conflict(
                    f"发布版 {release_id} 已发布，不能修改；请新建一份草稿",
                    {"release": release_id},
                )
            conn.execute(
                """UPDATE releases
                   SET note = ?, pages = ?, fallback_order = ?, copy = ?
                   WHERE id = ?""",
                (
                    payload["note"],
                    _dumps(payload["pages"]),
                    _dumps(payload["fallback_order"]),
                    _dumps(payload["copy_text"]),
                    release_id,
                ),
            )
            release = self._get_release(conn, release_id)
            preview = self.draft_preview(conn, release)
        return release, preview

    # ----------------------------------------------------------------- preview
    def draft_preview(
        self, conn: sqlite3.Connection, release: ReleaseRecord
    ) -> dict[str, Any]:
        models = [
            self._model_from_row(row)
            for row in conn.execute("SELECT * FROM models ORDER BY key").fetchall()
        ]
        return self._preview_models(release, models)

    def _preview_models(
        self, release: ReleaseRecord, models: Sequence[ModelRecord]
    ) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        for model in models:
            resolutions = [
                resolve_language(
                    pages=release.pages,
                    copy=release.copy,
                    fallback_order=release.fallback_order,
                    page_params=model.page_params,
                    target_language=language,
                )
                for language in model.required_languages
            ]
            failures = [r for r in resolutions if r.resolved_language is None]
            entries.append(
                {
                    "model": model.key,
                    "enabled": model.enabled,
                    "servable": not failures,
                    "languages": [r.as_dict() for r in resolutions],
                    "unserviceable_languages": [
                        r.target_language for r in failures
                    ],
                }
            )
        return {
            "servable_for_all_models": all(e["servable"] for e in entries),
            "servable_for_all_enabled_models": all(
                e["servable"] for e in entries if e["enabled"]
            ),
            "models": entries,
        }

    def preview_submission(self, submission: CopySubmission) -> dict[str, Any]:
        release = ReleaseRecord(
            id=0,
            note=submission.note,
            pages=tuple(submission.pages),
            fallback_order={
                lang: tuple(candidates)
                for lang, candidates in submission.fallback_order.items()
            },
            copy=submission.copy_text,
            status="draft",
            active=False,
            created_at="",
            published_at=None,
        )
        with self._snapshot() as conn:
            models = [
                self._model_from_row(row)
                for row in conn.execute(
                    "SELECT * FROM models ORDER BY key"
                ).fetchall()
            ]
        return self._preview_models(release, models)

    # ----------------------------------------------------------------- publish
    def _assert_model_servable(
        self,
        *,
        languages: Sequence[str],
        page_params: dict[str, Sequence[str]],
        release: ReleaseRecord,
        model_key: str,
        context: str,
    ) -> None:
        failures = unresolved_languages(
            languages=languages,
            pages=release.pages,
            copy=release.copy,
            fallback_order=release.fallback_order,
            page_params=page_params,
        )
        if failures:
            raise Unserviceable(
                f"{context}：发布版 {release.id} 不能服务机型 {model_key} 的 "
                + "、".join(r.target_language for r in failures),
                {
                    "model": model_key,
                    "release": release.id,
                    "languages": [self._failure_payload(r) for r in failures],
                },
            )

    def _failure_payload(self, resolution: Resolution) -> dict[str, Any]:
        return {
            **resolution.as_dict(),
            "reason": "候补链中没有各页齐全且占位符可填的语种",
        }

    def publish_release(
        self, release_id: int, plan: PublishPlan | None = None
    ) -> ReleaseRecord:
        with self._transaction() as conn:
            release = self._get_release(conn, release_id)
            if release.status != "draft":
                raise Conflict(
                    f"发布版 {release_id} 不是草稿（当前 {release.status}）",
                    {"release": release_id},
                )
            chain_fields = self._validate_publish_plan(conn, release, plan)
            return self._activate_checked(
                conn, release, reverted=False, chain_fields=chain_fields
            )

    def rollback_to(self, release_id: int) -> ReleaseRecord:
        """Re-activate an earlier published release.

        Used when a recently published revision must be withdrawn.  The same
        all-enabled-models check applies, so a rollback can never strand a
        model that was enabled in the meantime.
        """
        with self._transaction() as conn:
            release = self._get_release(conn, release_id)
            if release.status != "published":
                raise Conflict(
                    f"发布版 {release_id} 尚未发布（当前 {release.status}），"
                    "不能作为退回目标",
                    {"release": release_id},
                )
            if release.active:
                raise Conflict(
                    f"发布版 {release_id} 已经是当前生效版本",
                    {"release": release_id},
                )
            return self._activate_checked(conn, release, reverted=True)

    def _validate_publish_plan(
        self,
        conn: sqlite3.Connection,
        draft: ReleaseRecord,
        plan: PublishPlan | None,
    ) -> dict[str, Any]:
        """Validate the optional page-destination plan for a publish.

        Returns the chain columns to store on the new release.  A refused
        plan raises :class:`Conflict`; the caller's transaction rolls back,
        leaving the draft and the active release untouched.

        A plan (with destinations) is optional.  When no plan is supplied,
        every old page keeps the same key if the draft still contains it and
        is retired otherwise.  Supplying destinations requires a base release
        id, and that id must equal the currently active release.
        """
        active = self._active_release(conn)
        explicit = (
            {page: item.destination for page, item in plan.page_destinations.items()}
            if plan is not None
            else {}
        )
        base_id = plan.base_release_id if plan is not None else None
        if active is None:
            if base_id is not None:
                raise Conflict(
                    "当前没有生效的发布版，属于首次发布，不能填写所据版号",
                    {"code": "invalid_base", "base_release_id": base_id},
                )
            if explicit:
                raise Conflict(
                    "首次发布没有旧页可指定去向，请清空 page_destinations",
                    {"code": "invalid_base"},
                )
            return {"parent_id": None, "page_map": None, "page_map_base": None}

        if base_id is not None and base_id != active.id:
            raise Conflict(
                f"所据版号 {base_id} 与当前生效版 {active.id} 不符，"
                "拒绝发布；草稿与生效版均保留",
                {
                    "code": "base_mismatch",
                    "base_release_id": base_id,
                    "active_release": active.id,
                },
            )
        if explicit and base_id is None:
            raise Conflict(
                "提交旧页去向时必须附所据版号 base_release_id"
                f"（当前生效版为 {active.id}）",
                {"code": "base_required", "active_release": active.id},
            )

        unknown_sources = sorted(set(explicit) - set(active.pages))
        if unknown_sources:
            raise Conflict(
                f"所据版 {active.id} 中不存在页面："
                + "、".join(unknown_sources)
                + "；拒绝发布，草稿与生效版均保留",
                {
                    "code": "unknown_source_page",
                    "base_release": active.id,
                    "unknown_pages": unknown_sources,
                },
            )
        unknown_destinations = sorted(
            destination
            for destination in explicit.values()
            if destination is not None and destination not in draft.pages
        )
        if unknown_destinations:
            raise Conflict(
                "新发布版草稿中不存在目标页面："
                + "、".join(unknown_destinations)
                + "；拒绝发布，草稿与生效版均保留",
                {
                    "code": "unknown_destination_page",
                    "release": draft.id,
                    "unknown_pages": unknown_destinations,
                },
            )
        page_map = build_page_map(
            base_pages=active.pages,
            draft_pages=draft.pages,
            explicit=explicit,
        )
        return {
            "parent_id": active.id,
            "page_map": page_map,
            "page_map_base": active.id,
        }

    def _activate_checked(
        self,
        conn: sqlite3.Connection,
        release: ReleaseRecord,
        *,
        reverted: bool,
        chain_fields: dict[str, Any] | None = None,
    ) -> ReleaseRecord:
        models = [
            self._model_from_row(row)
            for row in conn.execute(
                "SELECT * FROM models WHERE enabled = 1 ORDER BY key"
            ).fetchall()
        ]
        blocked: list[dict[str, Any]] = []
        for model in models:
            failures = unresolved_languages(
                languages=model.required_languages,
                pages=release.pages,
                copy=release.copy,
                fallback_order=release.fallback_order,
                page_params=model.page_params,
            )
            if failures:
                blocked.append(
                    {
                        "model": model.key,
                        "languages": [
                            self._failure_payload(r) for r in failures
                        ],
                        "unserviceable_languages": [
                            r.target_language for r in failures
                        ],
                    }
                )
        if blocked:
            action = "退回" if reverted else "发布"
            raise Unserviceable(
                f"{action}被拒绝：发布版 {release.id} 不能服务已启用机型的语种 "
                + "；".join(
                    f"{item['model']}: {', '.join(item['unserviceable_languages'])}"
                    for item in blocked
                ),
                {
                    "release": release.id,
                    "blocked_models": blocked,
                    "reverted": reverted,
                },
            )
        now = _now()
        conn.execute("UPDATE releases SET active = 0 WHERE active = 1")
        if chain_fields is not None:
            # A fresh publish attaches the release to the chain that was
            # active when the plan was validated.  Rollbacks pass no chain
            # fields, so they never rewrite publication history.
            conn.execute(
                """UPDATE releases
                   SET status = 'published', active = 1,
                       published_at = COALESCE(published_at, ?),
                       parent_id = ?, page_map = ?, page_map_base = ?
                   WHERE id = ?""",
                (
                    now,
                    chain_fields["parent_id"],
                    None
                    if chain_fields["page_map"] is None
                    else _dumps(chain_fields["page_map"]),
                    chain_fields["page_map_base"],
                    release.id,
                ),
            )
        else:
            conn.execute(
                """UPDATE releases
                   SET status = 'published', active = 1,
                       published_at = COALESCE(published_at, ?)
                   WHERE id = ?""",
                (now, release.id),
            )
        return self._get_release(conn, release.id)

    # ------------------------------------------------------------------ enable
    def enable_model(self, key: str) -> tuple[ModelRecord, dict[str, Any]]:
        """Enable a model only if the active release serves all its languages."""
        with self._transaction() as conn:
            model = self._get_model(conn, key)
            release = self._active_release(conn)
            if release is None:
                raise Unserviceable(
                    f"机型 {key} 无法启用：当前没有生效的发布版，"
                    "所有语种都无法服务",
                    {
                        "model": key,
                        "active_release": None,
                        "languages": [
                            {
                                "requested_language": language,
                                "language": None,
                                "fallback_used": False,
                                "candidates": [],
                                "reason": "当前没有生效的发布版",
                            }
                            for language in model.required_languages
                        ],
                    },
                )
            self._assert_model_servable(
                languages=model.required_languages,
                page_params=model.page_params,
                release=release,
                model_key=key,
                context="启用机型被拒绝",
            )
            now = _now()
            if not model.enabled:
                conn.execute(
                    """UPDATE models
                       SET enabled = 1, enabled_at = ?, updated_at = ?
                       WHERE key = ?""",
                    (now, now, key),
                )
            updated = self._get_model(conn, key)
            resolutions = [
                resolve_language(
                    pages=release.pages,
                    copy=release.copy,
                    fallback_order=release.fallback_order,
                    page_params=updated.page_params,
                    target_language=language,
                )
                for language in updated.required_languages
            ]
        return updated, {
            "release": release.id,
            "languages": [r.as_dict() for r in resolutions],
        }

    def disable_model(self, key: str) -> ModelRecord:
        with self._transaction() as conn:
            self._get_model(conn, key)
            now = _now()
            conn.execute(
                """UPDATE models
                   SET enabled = 0, enabled_at = NULL, updated_at = ?
                   WHERE key = ?""",
                (now, key),
            )
            return self._get_model(conn, key)

    # ---------------------------------------------------------------- terminal
    def kiosk_copy(self, key: str, target_language: str) -> dict[str, Any]:
        with self._snapshot() as conn:
            model = self._get_model(conn, key)
            if not model.enabled:
                raise Conflict(
                    f"机型 {key} 未启用，无法提供文案",
                    {"model": key},
                )
            release = self._active_release(conn)
            if release is None:
                raise Conflict(
                    "当前没有生效的发布版，无法提供文案",
                    {"model": key},
                )
            if target_language not in model.required_languages:
                raise Conflict(
                    f"机型 {key} 申报支持的语种为 "
                    + "、".join(model.required_languages)
                    + f"，不支持 {target_language}",
                    {
                        "model": key,
                        "supported_languages": list(model.required_languages),
                    },
                )
            resolution = resolve_language(
                pages=release.pages,
                copy=release.copy,
                fallback_order=release.fallback_order,
                page_params=model.page_params,
                target_language=target_language,
            )
            if resolution.resolved_language is None:
                raise Unserviceable(
                    f"机型 {key} 的 {target_language} 当前无可用文案",
                    {
                        "model": key,
                        "release": release.id,
                        "languages": [self._failure_payload(resolution)],
                    },
                )
            language = resolution.resolved_language
            pages = [
                {
                    "page": page,
                    "index": index,
                    "text": release.copy[page][language],
                }
                for index, page in enumerate(release.pages, start=1)
            ]
            return {
                "model": model.key,
                "model_name": model.name,
                "release": release.id,
                "requested_language": target_language,
                "language": language,
                "fallback_used": resolution.fallback_used,
                "pages": pages,
            }

    # ------------------------------------------------------------------- links
    def _link_from_row(self, row: sqlite3.Row) -> LinkRecord:
        return LinkRecord(
            id=row["id"],
            origin_release_id=row["origin_release_id"],
            page=row["page"],
            note=row["note"],
            created_at=row["created_at"],
        )

    def _get_link(self, conn: sqlite3.Connection, link_id: int) -> LinkRecord:
        row = conn.execute(
            "SELECT * FROM links WHERE id = ?", (link_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"link {link_id} not found")
        return self._link_from_row(row)

    def create_link(self, request: LinkRequest) -> LinkRecord:
        """Mint a fixed link for a page of the currently active release."""
        with self._transaction() as conn:
            active = self._active_release(conn)
            if active is None:
                raise Conflict(
                    "当前没有生效的发布版，无法领取固定页链接",
                    {"code": "no_active_release"},
                )
            if request.page not in active.pages:
                raise NotFound(
                    f"生效版 {active.id} 中不存在页面 {request.page!r}，"
                    "无法领取该页的固定链接"
                )
            now = _now()
            cursor = conn.execute(
                """INSERT INTO links
                   (origin_release_id, page, note, created_at)
                   VALUES (?, ?, ?, ?)""",
                (active.id, request.page, request.note, now),
            )
            return self._get_link(conn, int(cursor.lastrowid))

    def list_links(self) -> list[LinkRecord]:
        with self._snapshot() as conn:
            rows = conn.execute(
                "SELECT * FROM links ORDER BY id"
            ).fetchall()
        return [self._link_from_row(row) for row in rows]

    def get_link(self, link_id: int) -> LinkRecord:
        with self._snapshot() as conn:
            return self._get_link(conn, link_id)

    @staticmethod
    def _chain_view(release: ReleaseRecord) -> ChainRelease:
        return ChainRelease(
            id=release.id,
            pages=release.pages,
            parent_id=release.parent_id,
            page_map=release.page_map,
        )

    def _load_chain(
        self, conn: sqlite3.Connection
    ) -> tuple[ReleaseRecord | None, dict[int, ReleaseRecord]]:
        active = self._active_release(conn)
        rows = conn.execute("SELECT * FROM releases ORDER BY id").fetchall()
        releases = {row["id"]: self._release_from_row(row) for row in rows}
        return active, releases

    def link_state(self, link_id: int) -> dict[str, Any]:
        """Current chain state of a link (for inspection endpoints)."""
        with self._snapshot() as conn:
            link = self._get_link(conn, link_id)
            active, releases = self._load_chain(conn)
            if active is None:
                return {
                    "link": link.as_dict(),
                    "active_release": None,
                    "state": NOT_ON_CHAIN,
                    "page": None,
                }
            trace = trace_link(
                origin_release_id=link.origin_release_id,
                origin_page=link.page,
                active_release_id=active.id,
                lookup=lambda rid: self._chain_view(releases[rid]),
            )
            return {
                "link": link.as_dict(),
                "active_release": active.id,
                "state": trace.status,
                "page": trace.page,
            }

    def resolve_link(
        self, link_id: int, model_key: str, target_language: str
    ) -> dict[str, Any]:
        """Resolve a scanned fixed link for an enabled kiosk model.

        Page destination and copy always come from the same active release;
        the language is chosen by the whole-workflow fallback rules used for
        ``/kiosk/{key}/copy``.
        """
        with self._snapshot() as conn:
            link = self._get_link(conn, link_id)
            model = self._get_model(conn, model_key)
            if not model.enabled:
                raise Conflict(
                    f"机型 {model_key} 未启用，无法解析固定链接",
                    {"model": model_key, "reason": "model_disabled"},
                )
            active, releases = self._load_chain(conn)
            if active is None:
                raise Conflict(
                    "当前没有生效的发布版，无法解析固定链接",
                    {"model": model_key, "reason": "no_active_release"},
                )
            if target_language not in model.required_languages:
                raise Conflict(
                    f"机型 {model_key} 申报支持的语种为 "
                    + "、".join(model.required_languages)
                    + f"，不支持 {target_language}",
                    {
                        "model": model_key,
                        "reason": "unsupported_language",
                        "supported_languages": list(model.required_languages),
                    },
                )
            trace = trace_link(
                origin_release_id=link.origin_release_id,
                origin_page=link.page,
                active_release_id=active.id,
                lookup=lambda rid: self._chain_view(releases[rid]),
            )
            if trace.status == NOT_ON_CHAIN:
                raise Conflict(
                    f"链接 {link_id} 的起始版本 {link.origin_release_id} 不在"
                    f"当前生效版 {active.id} 的发布链上，无对应页",
                    {
                        "reason": NOT_ON_CHAIN,
                        "link_id": link_id,
                        "origin_release_id": link.origin_release_id,
                        "active_release": active.id,
                    },
                )
            if trace.status == RETIRED:
                raise Conflict(
                    f"链接 {link_id} 指向的页面已在发布链上停用",
                    {
                        "reason": RETIRED,
                        "link_id": link_id,
                        "origin_release_id": link.origin_release_id,
                        "origin_page": link.page,
                        "active_release": active.id,
                    },
                )
            if trace.status != ACTIVE or trace.page is None:
                raise Conflict(
                    f"链接 {link_id} 在当前生效版 {active.id} 上无对应页",
                    {
                        "reason": PAGE_MISSING,
                        "link_id": link_id,
                        "active_release": active.id,
                    },
                )
            page = trace.page
            resolution = resolve_language(
                pages=active.pages,
                copy=active.copy,
                fallback_order=active.fallback_order,
                page_params=model.page_params,
                target_language=target_language,
            )
            if resolution.resolved_language is None:
                raise Unserviceable(
                    f"机型 {model_key} 的 {target_language} 当前无可用文案",
                    {
                        "model": model_key,
                        "release": active.id,
                        "languages": [self._failure_payload(resolution)],
                    },
                )
            language = resolution.resolved_language
            return {
                "link_id": link.id,
                "model": model.key,
                "model_name": model.name,
                "release": active.id,
                "origin_release_id": link.origin_release_id,
                "origin_page": link.page,
                "page": page,
                "page_index": active.pages.index(page) + 1,
                "text": active.copy[page][language],
                "requested_language": target_language,
                "language": language,
                "fallback_used": resolution.fallback_used,
            }
