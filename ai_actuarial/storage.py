from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ai_actuarial.ai_runtime import infer_embedding_dimension, infer_embedding_provider
from ai_actuarial.bilingual_metadata import with_shared_category
from ai_actuarial.postgres import (
    DatabaseConfig,
    PostgresConnection,
    initialize_postgresql_schema,
    resolve_data_root,
    resolve_database_config,
)
from ai_actuarial.shared_auth import AuthTokenRecord, canonical_token_group
from ai_actuarial.source_registry import (
    JOINED_SOURCE_KEY,
    SOURCE_JOIN,
    resolve_bookmark,
    resolve_source,
    source_fields,
    source_override_key,
    source_sql,
)

AGENTIC_READY_PUBLICATION_PROFILES = frozenset({"general", "regulation", "formula"})

MAX_EMBEDDING_VECTOR_JSON_BYTES = 2_000_000
_VISIBLE_SOURCE_FILE = "f.local_path IS NOT NULL AND f.local_path != '' AND f.deleted_at IS NULL"

# Preserve date-only imports. Interpret offset-free timestamps as UTC.
EASTERN_FILE_INTAKE_DATE_SQL = """
CASE WHEN f.first_seen ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
          AND ai_julianday(f.first_seen) IS NOT NULL THEN
    CASE WHEN length(f.first_seen) = 10 THEN f.first_seen::date
         WHEN substring(f.first_seen from 11) ~* '(z|[+-][0-9]{2}(:?[0-9]{2})?)$'
         THEN (f.first_seen::timestamptz AT TIME ZONE 'America/New_York')::date
         ELSE (f.first_seen::timestamp AT TIME ZONE 'UTC' AT TIME ZONE 'America/New_York')::date
    END
END
"""


def agentic_ready_publication_matches_scope(
    publication: Any,
    *,
    kb_id: str,
    profile: str,
) -> bool:
    if not isinstance(publication, Mapping) or publication.get("kb_id") != kb_id:
        return False
    stored_profile = publication.get("profile")
    if not isinstance(stored_profile, str):
        return False
    normalized_stored_profile = stored_profile.strip().lower()
    normalized_requested_profile = str(profile or "").strip().lower()
    return bool(
        normalized_stored_profile in AGENTIC_READY_PUBLICATION_PROFILES
        and normalized_stored_profile == normalized_requested_profile
    )


def _is_internal_category_label(category: str) -> bool:
    value = str(category or "").strip()
    return value.startswith("(") and value.endswith(")")


def _split_visible_categories(raw_category: str | None) -> list[str]:
    raw = str(raw_category or "").strip()
    if not raw:
        return []
    return [
        part
        for part in (segment.strip() for segment in raw.split(";"))
        if part and not _is_internal_category_label(part)
    ]


def _exclude_urls(urls: Iterable[str], column: str) -> tuple[str, tuple[str, ...]]:
    values = tuple(dict.fromkeys(url for url in urls if isinstance(url, str) and url))
    if not values:
        return "", ()
    return f"{column} NOT IN ({', '.join('?' for _ in values)})", values


def _timestamp_filters(column: str, start: str | None, end: str | None):
    filters = []
    params = []
    for operator, value in ((">=", start), ("<", end)):
        if value is not None:
            filters.append(
                f"{column} IS NOT NULL AND ai_julianday({column}) {operator} ai_julianday(?)"
            )
            params.append(value)
    return filters, params


class Storage:
    AGENTIC_READY_RESERVED_ATTEMPT_DISPOSITIONS = frozenset({"superseded_generation"})
    AGENTIC_READY_FUTURE_EXECUTION_POLICY = {
        "quiet_debounce_seconds": 60,
        "polling_seconds": 15,
        "sqlite_global_max_concurrency": 1,
        "single_flight_scope": "kb_id_profile",
        "automatic_retry": False,
        "staging_smoke_network": "none",
        "staging_smoke_timeout_seconds": 10,
        "non_empty_kb_requires_valid_reference": True,
        "empty_kb_requires_manual_publish_confirmation": True,
        "superseded_generation_minimum_age_days": 14,
        "superseded_generation_keep_latest": 2,
        "automatic_gc_enabled": False,
    }
    _AGENTIC_READY_SOURCE_EVENT_SEVERITY = {
        "membership_added": "soft_stale",
        "metadata_updated": "soft_stale",
        "builder_contract_changed": "soft_stale",
        "profile_contract_changed": "soft_stale",
        "chunk_binding_updated": "soft_stale",
        "chunk_content_updated": "soft_stale",
        "membership_removed": "hard_stale",
        "chunk_binding_removed": "hard_stale",
        "source_invalidated": "hard_stale",
        "source_deleted": "hard_stale",
        "access_scope_restricted": "hard_stale",
        "index_committed": "none",
        "embedding_index_committed": "none",
        "embedding_config_changed": "none",
    }

    # Allowlist for schema/migration helpers that interpolate table names into PRAGMA.
    _SCHEMA_TABLES = frozenset(
        {
            "files",
            "markdown_terminal_source_state",
            "pages",
            "blobs",
            "catalog_items",
            "auth_tokens",
            "audit_events",
            "api_tokens",
            "chunk_profiles",
            "file_chunk_sets",
            "global_chunks",
            "chunk_embeddings",
            "kb_chunk_bindings",
            "kb_index_versions",
            "kb_ready_index_state",
            "kb_index_items",
            "agentic_ready_manifests",
            "agentic_ready_publications",
            "agentic_ready_publication_gc",
            "agentic_ready_slots",
            "agentic_ready_source_state",
            "agentic_ready_automation",
            "agentic_ready_manual_operation_state",
            "agentic_ready_automation_lock",
            "weekly_update_summaries",
            "weekly_snapshots",
            "weekly_snapshot_members",
            "weekly_explanations",
            "rag_knowledge_bases",
            "users",
            "user_quotas",
            "user_activity_logs",
        }
    )

    def __init__(
        self,
        database: DatabaseConfig | str | None = None,
        *,
        data_root: str | Path | None = None,
    ) -> None:
        self.database = (
            database
            if isinstance(database, DatabaseConfig)
            else DatabaseConfig(database)
            if database is not None
            else resolve_database_config()
        )
        self.db_path = self.database  # Kept as an opaque compatibility name for service callers.
        self.data_root = (
            Path(data_root).expanduser().resolve() if data_root else resolve_data_root()
        )
        self._schema_only = False
        initialize_postgresql_schema(self.database)
        self._conn = PostgresConnection(self.database)
        self._tx_depth = 0
        self._agentic_ready_publication_columns_cache: frozenset[str] | None = None
        self._defer_schema_commits = False
        self._seed_taxonomy_state_if_empty()

    @classmethod
    def open_existing(
        cls,
        database: DatabaseConfig | str | None = None,
        *,
        data_root: str | Path | None = None,
    ) -> "Storage":
        """Open an existing schema without initialization; caller must precheck its version."""
        instance = cls.__new__(cls)
        instance.database = (
            database
            if isinstance(database, DatabaseConfig)
            else DatabaseConfig(database)
            if database is not None
            else resolve_database_config()
        )
        instance.db_path = instance.database
        instance.data_root = (
            Path(data_root).expanduser().resolve() if data_root else resolve_data_root()
        )
        instance._schema_only = False
        instance._conn = PostgresConnection(instance.database)
        instance._tx_depth = 0
        instance._agentic_ready_publication_columns_cache = None
        instance._defer_schema_commits = False
        return instance

    @classmethod
    def _legacy_sqlite_schema_for_validation(cls, db_path: str | Path = ":memory:") -> "Storage":
        """Build the frozen SQLite schema for explicit schema tests/import fixtures only."""
        instance = cls.__new__(cls)
        instance.database = None
        instance.db_path = str(db_path)
        instance.data_root = Path.cwd()
        instance._schema_only = True
        instance._conn = sqlite3.connect(str(db_path))
        instance._conn.execute("PRAGMA foreign_keys=ON")
        instance._tx_depth = 0
        instance._agentic_ready_publication_columns_cache = None
        instance._defer_schema_commits = False
        instance._init_schema()
        instance._conn.execute("PRAGMA user_version=16")
        instance._conn.commit()
        return instance

    @classmethod
    def open_read_only(
        cls,
        database: DatabaseConfig | str | None = None,
        *,
        data_root: str | Path | None = None,
    ) -> "Storage":
        """Load a repeatable-read PostgreSQL snapshot for non-mutating inspection."""
        instance = cls.__new__(cls)
        instance.database = (
            database
            if isinstance(database, DatabaseConfig)
            else DatabaseConfig(database)
            if database is not None
            else resolve_database_config()
        )
        instance.db_path = instance.database
        instance.data_root = (
            Path(data_root).expanduser().resolve() if data_root else resolve_data_root()
        )
        instance._schema_only = False
        instance._conn = PostgresConnection(instance.database, read_only=True)
        instance._conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        instance._tx_depth = 0
        instance._agentic_ready_publication_columns_cache = None
        instance._defer_schema_commits = False
        instance._read_only_snapshot = instance._publication_slot_snapshot()
        return instance

    def assert_read_only_snapshot_unchanged(self) -> None:
        self._conn.assert_read_only()
        expected = getattr(self, "_read_only_snapshot", None)
        if expected is None or self._publication_slot_snapshot() != expected:
            raise ValueError("ready-data inspection snapshot is unavailable or changed")
        current = PostgresConnection(self.database)
        try:
            slots = current.execute(
                "SELECT kb_id, profile, active_publication_id, previous_publication_id, "
                "publication_revision FROM agentic_ready_slots ORDER BY kb_id, profile"
            ).fetchall()
            latest = tuple(tuple(row) for row in slots)
        finally:
            current.close()
        if latest != expected:
            raise ValueError("ready-data publication changed during the inspection snapshot")

    def _publication_slot_snapshot(self) -> tuple[tuple[Any, ...], ...]:
        rows = self._conn.execute(
            "SELECT kb_id, profile, active_publication_id, previous_publication_id, "
            "publication_revision FROM agentic_ready_slots ORDER BY kb_id, profile"
        ).fetchall()
        return tuple(tuple(row) for row in rows)

    def _init_schema(self) -> None:
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY,
                url TEXT UNIQUE,
                sha256 TEXT,
                title TEXT,
                source_site TEXT,
                source_page_url TEXT,
                original_filename TEXT,
                local_path TEXT,
                bytes INTEGER,
                content_type TEXT,
                last_modified TEXT,
                etag TEXT,
                published_time TEXT,
                first_seen TEXT,
                last_seen TEXT,
                crawl_time TEXT,
                content_kind TEXT DEFAULT 'file'
            )
            """)
        # Migrate: Check if deleted_at exists, if not add it
        try:
            self._conn.execute("SELECT deleted_at FROM files LIMIT 1")
        except sqlite3.OperationalError:
            self._conn.execute("ALTER TABLE files ADD COLUMN deleted_at TEXT")

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS manifest_raw (
                manifest_id TEXT PRIMARY KEY,
                schema_version TEXT,
                source_id TEXT,
                run_id TEXT,
                manifest_json TEXT,
                ingested_at TEXT
            )
            """)

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS markdown_terminal_source_state (
                file_url TEXT PRIMARY KEY,
                terminal_code TEXT NOT NULL,
                source_fingerprint TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(file_url) REFERENCES files(url) ON DELETE CASCADE
            )
            """)

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS pages (
                id INTEGER PRIMARY KEY,
                url TEXT UNIQUE,
                last_seen TEXT
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS blobs (
                sha256 TEXT PRIMARY KEY,
                canonical_path TEXT,
                bytes INTEGER,
                content_type TEXT,
                first_seen TEXT,
                last_seen TEXT
            )
            """)
        # catalog_items: incremental catalog state tracking
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS catalog_items (
                file_url TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                pipeline_version TEXT NOT NULL,
                processed_at TEXT,
                status TEXT NOT NULL DEFAULT 'ok',
                error TEXT,
                keywords TEXT,
                summary TEXT,
                category TEXT,
                bilingual_metadata_json TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_catalog_items_status ON catalog_items(status)
            """)

        # taxonomy_state: single-row marker of the last applied categories.yaml hash
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS taxonomy_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                applied_hash TEXT NOT NULL,
                applied_categories TEXT,
                applied_at TEXT
            )
            """)

        # auth_tokens: token-based authentication for public deployments
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS auth_tokens (
                id INTEGER PRIMARY KEY,
                subject TEXT NOT NULL,
                group_name TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT,
                last_used_at TEXT,
                revoked_at TEXT,
                expires_at TEXT,
                token_type TEXT NOT NULL DEFAULT 'standard'
            )
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_auth_tokens_active ON auth_tokens(is_active)
            """)

        # audit_events: security/audit log for sensitive operations (optional)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY,
                token_id INTEGER,
                event_type TEXT NOT NULL,
                resource TEXT,
                detail TEXT,
                ip TEXT,
                created_at TEXT
            )
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_audit_events_created_at ON audit_events(created_at)
            """)

        # api_tokens: encrypted API keys for LLM and other external service providers
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS api_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'llm',
                instance_id TEXT NOT NULL DEFAULT 'default',
                label TEXT,
                is_default INTEGER NOT NULL DEFAULT 1,
                api_key_encrypted TEXT NOT NULL,
                api_base_url TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT,
                updated_at TEXT,
                notes TEXT
            )
            """)
        self._ensure_columns(
            "api_tokens",
            {
                "instance_id": "TEXT DEFAULT 'default'",
                "label": "TEXT",
                "is_default": "INTEGER DEFAULT 1",
            },
        )
        self._conn.execute(
            "UPDATE api_tokens SET instance_id = 'default' WHERE instance_id IS NULL OR instance_id = ''"
        )
        self._conn.execute(
            "UPDATE api_tokens SET label = provider || ' (' || category || ')' WHERE label IS NULL OR label = ''"
        )
        self._conn.execute("UPDATE api_tokens SET is_default = 1 WHERE is_default IS NULL")
        self._conn.execute("DROP INDEX IF EXISTS idx_api_tokens_provider_category")
        self._conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_api_tokens_provider_category_instance
            ON api_tokens(provider, category, instance_id)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_api_tokens_provider_category_default
            ON api_tokens(provider, category, is_default)
            """)
        self._schema_commit()
        self._ensure_columns(
            "files",
            {
                "source_page_url": "TEXT",
                "original_filename": "TEXT",
                "bytes": "INTEGER",
                "content_type": "TEXT",
                "last_modified": "TEXT",
                "etag": "TEXT",
                "published_time": "TEXT",
                "crawl_time": "TEXT",
            },
        )
        self._ensure_columns(
            "catalog_items",
            {
                "file_sha256": "TEXT",
                "sha256": "TEXT",
                "catalog_version": "TEXT",
                "pipeline_version": "TEXT",
                "processed_at": "TEXT",
                "status": "TEXT DEFAULT 'ok'",
                "error": "TEXT",
                "keywords": "TEXT",
                "summary": "TEXT",
                "category": "TEXT",
                "bilingual_metadata_json": "TEXT",
                "updated_at": "TEXT",
                "markdown_content": "TEXT",
                "markdown_updated_at": "TEXT",
                "markdown_source": "TEXT",
                "rag_chunk_count": "INTEGER DEFAULT 0",
                "rag_indexed": "INTEGER DEFAULT 0",
                "rag_indexed_at": "TEXT",
            },
        )
        self._migrate_catalog_items()

        # Minimal auth schema migrations (future-proofing)
        self._ensure_columns(
            "auth_tokens",
            {
                "subject": "TEXT",
                "group_name": "TEXT",
                "token_hash": "TEXT",
                "is_active": "INTEGER",
                "created_at": "TEXT",
                "last_used_at": "TEXT",
                "revoked_at": "TEXT",
                "expires_at": "TEXT",
                "token_type": "TEXT NOT NULL DEFAULT 'standard'",
            },
        )

        self._ensure_columns(
            "audit_events",
            {
                "token_id": "INTEGER",
                "event_type": "TEXT",
                "resource": "TEXT",
                "detail": "TEXT",
                "ip": "TEXT",
                "created_at": "TEXT",
            },
        )
        self._init_global_chunk_schema()
        self._init_user_management_schema()

    def _init_user_management_schema(self) -> None:
        """Initialize schema for email-based user management with quotas."""
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'registered',
                is_active INTEGER NOT NULL DEFAULT 1,
                email_verified INTEGER NOT NULL DEFAULT 0,
                display_name TEXT,
                notes TEXT,
                created_at TEXT,
                last_login_at TEXT,
                email_verified_at TEXT
            )
            """)
        # email has UNIQUE constraint above which already creates an index.
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_users_role ON users(role)")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS user_quotas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                ip_address TEXT,
                quota_date TEXT NOT NULL,
                ai_chat_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT,
                updated_at TEXT
            )
            """)
        # Partial unique indexes allow INSERT OR IGNORE / ON CONFLICT semantics
        # while tolerating NULLs in the non-keyed column.
        self._conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_uq_user_quotas_user
            ON user_quotas(user_id, quota_date)
            WHERE user_id IS NOT NULL
            """)
        self._conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_uq_user_quotas_ip
            ON user_quotas(ip_address, quota_date)
            WHERE ip_address IS NOT NULL
            """)
        # Plain composite indexes (kept for query planner on NULL-keyed lookups)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_quotas_user_date ON user_quotas(user_id, quota_date)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_quotas_ip_date ON user_quotas(ip_address, quota_date)"
        )
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS user_activity_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                ip_address TEXT,
                action TEXT NOT NULL,
                resource TEXT,
                detail TEXT,
                created_at TEXT
            )
            """)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_activity_user ON user_activity_logs(user_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_activity_created ON user_activity_logs(created_at)"
        )
        self._schema_commit()

    def _init_global_chunk_schema(self) -> None:
        """Initialize schema for global chunk generation and KB composition."""
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS chunk_profiles (
                profile_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                config_hash TEXT NOT NULL UNIQUE,
                config_json TEXT NOT NULL,
                chunk_size INTEGER NOT NULL,
                chunk_overlap INTEGER NOT NULL,
                splitter TEXT NOT NULL,
                tokenizer TEXT NOT NULL,
                version TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS file_chunk_sets (
                chunk_set_id TEXT PRIMARY KEY,
                file_url TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                markdown_hash TEXT NOT NULL,
                profile_config_hash TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ready',
                chunk_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(file_url, markdown_hash, profile_id, profile_config_hash),
                FOREIGN KEY(file_url) REFERENCES files(url) ON DELETE CASCADE,
                FOREIGN KEY(profile_id) REFERENCES chunk_profiles(profile_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS global_chunks (
                chunk_id TEXT PRIMARY KEY,
                chunk_set_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                content TEXT NOT NULL,
                token_count INTEGER NOT NULL DEFAULT 0,
                section_hierarchy TEXT,
                content_hash TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(chunk_set_id, chunk_index),
                FOREIGN KEY(chunk_set_id) REFERENCES file_chunk_sets(chunk_set_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS chunk_embeddings (
                chunk_id TEXT NOT NULL,
                embedding_identity_key TEXT NOT NULL,
                embedding_provider TEXT NOT NULL,
                embedding_model TEXT NOT NULL,
                dimension INTEGER NOT NULL,
                config_fingerprint TEXT NOT NULL,
                vector_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ready',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                validated_at TEXT,
                failure_reason TEXT,
                PRIMARY KEY (chunk_id, embedding_identity_key),
                FOREIGN KEY(chunk_id) REFERENCES global_chunks(chunk_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS kb_chunk_bindings (
                kb_id TEXT NOT NULL,
                file_url TEXT NOT NULL,
                chunk_set_id TEXT NOT NULL,
                bound_at TEXT NOT NULL,
                bound_by TEXT,
                binding_mode TEXT NOT NULL DEFAULT 'pin',
                target_profile_id TEXT,
                PRIMARY KEY (kb_id, file_url, chunk_set_id),
                FOREIGN KEY(file_url) REFERENCES files(url) ON DELETE CASCADE,
                FOREIGN KEY(chunk_set_id) REFERENCES file_chunk_sets(chunk_set_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS kb_index_versions (
                index_version_id TEXT PRIMARY KEY,
                kb_id TEXT NOT NULL,
                embedding_provider TEXT NOT NULL DEFAULT 'openai',
                embedding_model TEXT NOT NULL,
                embedding_dimension INTEGER,
                embedding_identity_key TEXT NOT NULL DEFAULT '',
                binding_snapshot_fingerprint TEXT NOT NULL DEFAULT '',
                index_type TEXT NOT NULL,
                status TEXT NOT NULL,
                artifact_path TEXT,
                artifact_digest TEXT NOT NULL DEFAULT '',
                chunk_count INTEGER NOT NULL DEFAULT 0,
                built_at TEXT,
                created_at TEXT NOT NULL
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS kb_ready_index_state (
                kb_id TEXT PRIMARY KEY,
                index_version_id TEXT NOT NULL,
                embedding_provider TEXT NOT NULL,
                embedding_model TEXT NOT NULL,
                embedding_dimension INTEGER,
                embedding_identity_key TEXT NOT NULL DEFAULT '',
                binding_snapshot_fingerprint TEXT NOT NULL DEFAULT '',
                artifact_path TEXT NOT NULL DEFAULT '',
                artifact_digest TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS kb_index_items (
                index_version_id TEXT NOT NULL,
                chunk_id TEXT NOT NULL,
                vector_ordinal INTEGER NOT NULL,
                PRIMARY KEY (index_version_id, chunk_id),
                UNIQUE (index_version_id, vector_ordinal),
                FOREIGN KEY(index_version_id) REFERENCES kb_index_versions(index_version_id) ON DELETE CASCADE,
                FOREIGN KEY(chunk_id) REFERENCES global_chunks(chunk_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS agentic_ready_manifests (
                manifest_id TEXT PRIMARY KEY,
                kb_id TEXT NOT NULL,
                profile TEXT NOT NULL,
                profile_version TEXT NOT NULL,
                status TEXT NOT NULL,
                output_dir TEXT,
                artifact_files_json TEXT,
                doc_count INTEGER NOT NULL DEFAULT 0,
                section_count INTEGER NOT NULL DEFAULT 0,
                built_at TEXT,
                source_db TEXT,
                schema_versions_json TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(kb_id, profile),
                FOREIGN KEY(kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS agentic_ready_publications (
                publication_id TEXT PRIMARY KEY,
                kb_id TEXT NOT NULL,
                index_version_id TEXT,
                source_version_kind TEXT NOT NULL,
                source_version_id TEXT NOT NULL,
                profile TEXT NOT NULL,
                profile_version TEXT NOT NULL,
                status TEXT NOT NULL,
                output_dir TEXT NOT NULL,
                artifact_files_json TEXT NOT NULL DEFAULT '[]',
                doc_count INTEGER NOT NULL DEFAULT 0,
                section_count INTEGER NOT NULL DEFAULT 0,
                built_at TEXT,
                artifact_digest TEXT NOT NULL,
                source_db TEXT,
                schema_versions_json TEXT NOT NULL DEFAULT '{}',
                smoke_result_json TEXT NOT NULL DEFAULT '{}',
                error_message TEXT,
                validated_at TEXT,
                published_at TEXT,
                attempt_disposition TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS agentic_ready_slots (
                kb_id TEXT NOT NULL,
                profile TEXT NOT NULL,
                active_publication_id TEXT,
                previous_publication_id TEXT,
                publication_revision INTEGER NOT NULL DEFAULT 0,
                automatic_build_enabled INTEGER NOT NULL DEFAULT 0,
                automatic_publish_enabled INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(kb_id, profile),
                FOREIGN KEY(kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE,
                FOREIGN KEY(active_publication_id) REFERENCES agentic_ready_publications(publication_id),
                FOREIGN KEY(previous_publication_id) REFERENCES agentic_ready_publications(publication_id)
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS agentic_ready_source_state (
                kb_id TEXT NOT NULL,
                profile TEXT NOT NULL,
                event_generation INTEGER NOT NULL DEFAULT 0,
                pending_evaluation_generation INTEGER,
                evaluated_generation INTEGER NOT NULL DEFAULT 0,
                pending_severity TEXT NOT NULL DEFAULT 'none',
                pending_reasons_json TEXT NOT NULL DEFAULT '[]',
                evaluated_severity TEXT NOT NULL DEFAULT 'none',
                evaluated_reasons_json TEXT NOT NULL DEFAULT '[]',
                evaluated_source_version_kind TEXT NOT NULL DEFAULT '',
                evaluated_source_version_id TEXT NOT NULL DEFAULT '',
                evaluated_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(kb_id, profile),
                CHECK(pending_severity IN ('none', 'soft_stale', 'hard_stale')),
                CHECK(evaluated_severity IN ('none', 'soft_stale', 'hard_stale')),
                FOREIGN KEY(kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS agentic_ready_automation (
                kb_id TEXT NOT NULL,
                profile TEXT NOT NULL,
                automation_state TEXT NOT NULL DEFAULT 'idle',
                running_generation INTEGER,
                last_attempted_generation INTEGER NOT NULL DEFAULT 0,
                claim_token TEXT,
                claimed_at TEXT,
                lease_expires_at TEXT,
                last_attempt_publication_id TEXT,
                last_success_at TEXT,
                last_error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY(kb_id, profile),
                CHECK(automation_state IN (
                    'idle', 'running', 'awaiting_publish', 'succeeded',
                    'failed', 'pending'
                )),
                FOREIGN KEY(kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE,
                FOREIGN KEY(last_attempt_publication_id)
                    REFERENCES agentic_ready_publications(publication_id) ON DELETE SET NULL
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS agentic_ready_manual_operation_state (
                kb_id TEXT NOT NULL,
                profile TEXT NOT NULL,
                operation_kind TEXT NOT NULL,
                operation_state TEXT NOT NULL,
                operation_at TEXT NOT NULL,
                PRIMARY KEY(kb_id, profile),
                CHECK(operation_kind IN ('publish', 'rollback')),
                CHECK(operation_state IN ('succeeded', 'failed')),
                FOREIGN KEY(kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS agentic_ready_automation_lock (
                lock_name TEXT PRIMARY KEY,
                claim_token TEXT,
                claimed_at TEXT,
                lease_expires_at TEXT,
                updated_at TEXT NOT NULL
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS agentic_ready_publication_gc (
                publication_id TEXT PRIMARY KEY,
                retention_class TEXT NOT NULL,
                state TEXT NOT NULL,
                marked_at TEXT NOT NULL,
                claim_token TEXT,
                quarantine_dir TEXT,
                claimed_at TEXT,
                lease_expires_at TEXT,
                deleted_at TEXT,
                last_error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                CHECK(retention_class = 'redundant_duplicate'),
                CHECK(state IN ('eligible', 'claimed', 'deleted', 'delete_failed')),
                FOREIGN KEY(publication_id)
                    REFERENCES agentic_ready_publications(publication_id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS weekly_update_summaries (
                id TEXT PRIMARY KEY,
                period_start TEXT NOT NULL,
                period_end TEXT NOT NULL,
                generated_at TEXT NOT NULL,
                file_count INTEGER NOT NULL DEFAULT 0,
                files_json TEXT NOT NULL DEFAULT '[]',
                summary_markdown TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                UNIQUE(period_start, period_end)
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS weekly_snapshots (
                id TEXT PRIMARY KEY,
                period_start TEXT NOT NULL,
                period_end TEXT NOT NULL,
                generated_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'published',
                file_count INTEGER NOT NULL DEFAULT 0,
                summary_markdown TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                CHECK(status IN ('published', 'superseded', 'failed'))
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS weekly_snapshot_members (
                snapshot_id TEXT NOT NULL,
                file_url TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                original_filename TEXT,
                ordinal INTEGER NOT NULL,
                PRIMARY KEY(snapshot_id, file_url),
                FOREIGN KEY(snapshot_id) REFERENCES weekly_snapshots(id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS weekly_explanations (
                snapshot_id TEXT PRIMARY KEY,
                input_fingerprint TEXT NOT NULL,
                explanation_zh TEXT NOT NULL DEFAULT '',
                explanation_en TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                prompt_version TEXT NOT NULL,
                generated_at TEXT NOT NULL,
                status TEXT NOT NULL,
                error TEXT NOT NULL DEFAULT '',
                coverage_json TEXT NOT NULL DEFAULT '{}',
                claim_fingerprint TEXT NOT NULL DEFAULT '',
                claim_token TEXT NOT NULL DEFAULT '',
                claim_expires_at TEXT NOT NULL DEFAULT '',
                CHECK(status IN ('complete', 'failed')),
                FOREIGN KEY(snapshot_id) REFERENCES weekly_snapshots(id) ON DELETE CASCADE
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS pipeline_run (
                run_id TEXT PRIMARY KEY,
                correlation_id TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                watermark TEXT NOT NULL DEFAULT '',
                lease_owner TEXT,
                lease_expires_at TEXT,
                started_at TEXT,
                finished_at TEXT,
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS pipeline_stage (
                run_id TEXT NOT NULL,
                stage_name TEXT NOT NULL,
                stage_order INTEGER NOT NULL DEFAULT 0,
                options_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                checkpoint_json TEXT NOT NULL DEFAULT '{}',
                retry_count INTEGER NOT NULL DEFAULT 0,
                committed_artifacts_json TEXT NOT NULL DEFAULT '[]',
                error TEXT NOT NULL DEFAULT '',
                started_at TEXT,
                finished_at TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(run_id, stage_name),
                FOREIGN KEY(run_id) REFERENCES pipeline_run(run_id)
            )
            """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS child_run (
                child_run_id TEXT PRIMARY KEY,
                parent_run_id TEXT NOT NULL,
                correlation_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                partial INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(parent_run_id) REFERENCES pipeline_run(run_id)
            )
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_pipeline_run_status
            ON pipeline_run(status)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_child_run_parent_run_id
            ON child_run(parent_run_id)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_file_chunk_sets_file_url
            ON file_chunk_sets(file_url)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_file_chunk_sets_profile_id
            ON file_chunk_sets(profile_id)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_file_chunk_sets_latest
            ON file_chunk_sets(
                file_url, profile_id, updated_at DESC, created_at DESC, chunk_set_id DESC
            )
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_global_chunks_chunk_set_id
            ON global_chunks(chunk_set_id)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_global_chunks_stats_metadata
            ON global_chunks(chunk_set_id, chunk_id)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_chunk_embeddings_identity
            ON chunk_embeddings(embedding_identity_key)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_chunk_embeddings_stats_metadata
            ON chunk_embeddings(
                embedding_identity_key, chunk_id, embedding_provider,
                embedding_model, dimension, config_fingerprint, status
            )
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_kb_chunk_bindings_kb_id
            ON kb_chunk_bindings(kb_id)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_kb_chunk_bindings_file_url
            ON kb_chunk_bindings(file_url)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_kb_index_versions_kb_id
            ON kb_index_versions(kb_id)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_agentic_ready_manifests_kb_profile
            ON agentic_ready_manifests(kb_id, profile)
            """)
        self._migrate_agentic_ready_publication_attempt_schema()
        self._ensure_columns(
            "agentic_ready_publications",
            {
                "attempt_disposition": "TEXT NOT NULL DEFAULT ''",
                "smoke_result_json": "TEXT NOT NULL DEFAULT '{}'",
            },
        )
        self._ensure_columns(
            "agentic_ready_slots",
            {
                "automatic_build_enabled": "INTEGER NOT NULL DEFAULT 0",
                "publication_revision": "INTEGER NOT NULL DEFAULT 0",
            },
        )
        self._conn.execute("""
            UPDATE agentic_ready_slots
            SET automatic_build_enabled = 1
            WHERE automatic_publish_enabled = 1
              AND automatic_build_enabled = 0
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_agentic_ready_publications_kb_profile
            ON agentic_ready_publications(kb_id, profile, created_at DESC)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_agentic_ready_publications_identity
            ON agentic_ready_publications(
                kb_id, source_version_kind, source_version_id, profile,
                artifact_digest, created_at DESC
            )
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_agentic_ready_publication_gc_retention
            ON agentic_ready_publication_gc(retention_class, state, marked_at, publication_id)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_agentic_ready_automation_candidate
            ON agentic_ready_automation(automation_state, lease_expires_at, updated_at)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_weekly_update_summaries_period
            ON weekly_update_summaries(period_start, period_end)
            """)
        self._conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_weekly_snapshots_published_period
            ON weekly_snapshots(period_start, period_end)
            WHERE status = 'published'
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_weekly_snapshots_list
            ON weekly_snapshots(status, period_end DESC, generated_at DESC)
            """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_weekly_snapshot_members_page
            ON weekly_snapshot_members(snapshot_id, ordinal)
            """)
        self._ensure_columns(
            "kb_index_versions",
            {
                "embedding_provider": "TEXT NOT NULL DEFAULT 'openai'",
                "embedding_dimension": "INTEGER",
                "embedding_identity_key": "TEXT NOT NULL DEFAULT ''",
                "binding_snapshot_fingerprint": "TEXT NOT NULL DEFAULT ''",
                "artifact_digest": "TEXT NOT NULL DEFAULT ''",
            },
        )
        self._ensure_columns(
            "kb_ready_index_state",
            {
                "embedding_identity_key": "TEXT NOT NULL DEFAULT ''",
                "binding_snapshot_fingerprint": "TEXT NOT NULL DEFAULT ''",
                "artifact_path": "TEXT NOT NULL DEFAULT ''",
                "artifact_digest": "TEXT NOT NULL DEFAULT ''",
            },
        )
        rows = self._conn.execute("""
            SELECT index_version_id, embedding_provider, embedding_model, embedding_dimension
            FROM kb_index_versions
            """).fetchall()
        for row in rows:
            index_version_id, provider, model, dimension = row
            resolved_provider = (
                str(provider or "").strip().lower()
                or infer_embedding_provider(model, fallback="openai")
                or "openai"
            )
            resolved_dimension = (
                int(dimension) if dimension not in (None, "") else infer_embedding_dimension(model)
            )
            if (
                resolved_provider != str(provider or "").strip().lower()
                or resolved_dimension != dimension
            ):
                self._conn.execute(
                    """
                    UPDATE kb_index_versions
                    SET embedding_provider = ?, embedding_dimension = ?
                    WHERE index_version_id = ?
                    """,
                    (resolved_provider, resolved_dimension, index_version_id),
                )
        if self._table_exists("rag_knowledge_bases"):
            self._conn.execute("""
                DELETE FROM kb_ready_index_state
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM rag_knowledge_bases AS kb
                    WHERE kb.kb_id = kb_ready_index_state.kb_id
                )
                """)
            kb_has_created_at = "created_at" in {
                str(row[1])
                for row in self._conn.execute("PRAGMA table_info(rag_knowledge_bases)").fetchall()
            }
            if kb_has_created_at:
                self._conn.execute("""
                    DELETE FROM kb_ready_index_state
                    WHERE EXISTS (
                    SELECT 1
                    FROM rag_knowledge_bases AS kb
                    WHERE kb.kb_id = kb_ready_index_state.kb_id
                      AND ai_julianday(kb_ready_index_state.updated_at)
                          < ai_julianday(kb.created_at)
                    )
                    """)
            lifecycle_predicate = (
                "AND ai_julianday(current.created_at) >= ai_julianday(kb.created_at)"
                if kb_has_created_at
                else ""
            )
            self._conn.execute(f"""
                INSERT OR IGNORE INTO kb_ready_index_state (
                    kb_id, index_version_id, embedding_provider,
                    embedding_model, embedding_dimension, updated_at
                )
                SELECT
                    current.kb_id,
                    current.index_version_id,
                    current.embedding_provider,
                    current.embedding_model,
                    current.embedding_dimension,
                    current.created_at
                FROM kb_index_versions AS current
                JOIN rag_knowledge_bases AS kb ON kb.kb_id = current.kb_id
                WHERE current.status = 'ready'
                  {lifecycle_predicate}
                  AND NOT EXISTS (
                      SELECT 1
                      FROM kb_index_versions AS newer
                      WHERE newer.kb_id = current.kb_id
                        AND newer.status = 'ready'
                        AND (
                            newer.created_at > current.created_at
                            OR (
                                newer.created_at = current.created_at
                                AND newer.index_version_id > current.index_version_id
                            )
                        )
                  )
                """)
        self._ensure_columns(
            "kb_chunk_bindings",
            {
                "binding_mode": "TEXT NOT NULL DEFAULT 'pin'",
                "target_profile_id": "TEXT",
            },
        )
        self._ensure_columns(
            "agentic_ready_manifests",
            {
                "publication_id": "TEXT",
                "index_version_id": "TEXT",
                "source_version_kind": "TEXT",
                "source_version_id": "TEXT",
                "artifact_digest": "TEXT",
            },
        )
        self._ensure_rag_kb_embedding_columns()
        self._schema_commit()

    def _migrate_agentic_ready_publication_attempt_schema(self) -> None:
        """Remove the draft logical-identity UNIQUE constraint without losing slots."""
        identity_columns = {
            "kb_id",
            "source_version_kind",
            "source_version_id",
            "profile",
            "artifact_digest",
        }
        has_identity_unique = False
        for row in self._conn.execute("PRAGMA index_list(agentic_ready_publications)").fetchall():
            if not bool(row[2]):
                continue
            columns = {
                str(item[2])
                for item in self._conn.execute(
                    f"PRAGMA index_info({json.dumps(str(row[1]))})"
                ).fetchall()
            }
            if columns == identity_columns:
                has_identity_unique = True
                break
        if not has_identity_unique:
            return

        replacement = "agentic_ready_publications_attempts_new"
        self._schema_commit()
        foreign_keys_enabled = bool(self._conn.execute("PRAGMA foreign_keys").fetchone()[0])
        self._conn.execute("PRAGMA foreign_keys=OFF")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(f"DROP TABLE IF EXISTS {replacement}")
            self._conn.execute(f"""
                CREATE TABLE {replacement} (
                    publication_id TEXT PRIMARY KEY,
                    kb_id TEXT NOT NULL,
                    index_version_id TEXT,
                    source_version_kind TEXT NOT NULL,
                    source_version_id TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    profile_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_dir TEXT NOT NULL,
                    artifact_files_json TEXT NOT NULL DEFAULT '[]',
                    doc_count INTEGER NOT NULL DEFAULT 0,
                    section_count INTEGER NOT NULL DEFAULT 0,
                    built_at TEXT,
                    artifact_digest TEXT NOT NULL,
                    source_db TEXT,
                    schema_versions_json TEXT NOT NULL DEFAULT '{{}}',
                    error_message TEXT,
                    validated_at TEXT,
                    published_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE
                )
                """)
            columns = (
                "publication_id, kb_id, index_version_id, source_version_kind, "
                "source_version_id, profile, profile_version, status, output_dir, "
                "artifact_files_json, doc_count, section_count, built_at, "
                "artifact_digest, source_db, schema_versions_json, error_message, "
                "validated_at, published_at, created_at, updated_at"
            )
            self._conn.execute(
                f"INSERT INTO {replacement} ({columns}) "
                f"SELECT {columns} FROM agentic_ready_publications"
            )
            self._conn.execute("DROP TABLE agentic_ready_publications")
            self._conn.execute(f"ALTER TABLE {replacement} RENAME TO agentic_ready_publications")
            violations = []
            for table in (
                "agentic_ready_publications",
                "agentic_ready_slots",
            ):
                violations.extend(
                    self._conn.execute(f"PRAGMA foreign_key_check({table})").fetchall()
                )
            if violations:
                raise RuntimeError(
                    "ready-data publication attempt migration broke foreign-key references"
                )
            self._schema_commit()
        except Exception:
            self._conn.rollback()
            raise
        finally:
            self._conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys_enabled else 'OFF'}")
            restored = bool(self._conn.execute("PRAGMA foreign_keys").fetchone()[0])
            if restored != foreign_keys_enabled:
                raise RuntimeError(
                    "ready-data publication migration could not restore foreign-key mode"
                )

    def _ensure_columns(self, table: str, columns: dict[str, str]) -> None:
        if table not in self._SCHEMA_TABLES:
            raise ValueError(f"Invalid table name for schema migration: {table!r}")
        if self._schema_only:
            existing = {
                str(row[1]) for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
        else:
            existing = self._conn.table_columns(table)
        for name, col_type in columns.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}")
        self._schema_commit()

    def _ensure_rag_kb_embedding_columns(self) -> None:
        if self._schema_only:
            existing = {
                str(row[1])
                for row in self._conn.execute("PRAGMA table_info(rag_knowledge_bases)").fetchall()
            }
        else:
            existing = self._conn.table_columns("rag_knowledge_bases")
        if not existing:
            return
        changed = False
        if "embedding_provider" not in existing:
            self._conn.execute(
                "ALTER TABLE rag_knowledge_bases ADD COLUMN embedding_provider TEXT NOT NULL DEFAULT 'openai'"
            )
            changed = True
        if "embedding_dimension" not in existing:
            self._conn.execute(
                "ALTER TABLE rag_knowledge_bases ADD COLUMN embedding_dimension INTEGER"
            )
            changed = True
        if "embedding_identity_key" not in existing:
            self._conn.execute(
                "ALTER TABLE rag_knowledge_bases ADD COLUMN embedding_identity_key TEXT NOT NULL DEFAULT ''"
            )
            changed = True
        if "chunk_profile_id" not in existing:
            self._conn.execute("ALTER TABLE rag_knowledge_bases ADD COLUMN chunk_profile_id TEXT")
            changed = True
        if "index_dirty_at" not in existing:
            self._conn.execute("ALTER TABLE rag_knowledge_bases ADD COLUMN index_dirty_at TEXT")
            changed = True
        rows = self._conn.execute("""
            SELECT kb_id, embedding_provider, embedding_model, embedding_dimension
            FROM rag_knowledge_bases
            """).fetchall()
        for kb_id, provider, model, dimension in rows:
            resolved_provider = (
                str(provider or "").strip().lower()
                or infer_embedding_provider(model, fallback="openai")
                or "openai"
            )
            resolved_dimension = (
                int(dimension) if dimension not in (None, "") else infer_embedding_dimension(model)
            )
            if (
                resolved_provider != str(provider or "").strip().lower()
                or resolved_dimension != dimension
            ):
                self._conn.execute(
                    """
                    UPDATE rag_knowledge_bases
                    SET embedding_provider = ?, embedding_dimension = ?
                    WHERE kb_id = ?
                    """,
                    (resolved_provider, resolved_dimension, kb_id),
                )
                changed = True
        if changed:
            self._schema_commit()

    def _schema_commit(self) -> None:
        if getattr(self, "_defer_schema_commits", False):
            return
        self._conn.commit()

    def _table_exists(self, table: str) -> bool:
        if self._schema_only:
            row = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
                (table,),
            ).fetchone()
            return row is not None
        return self._conn.table_exists(table)

    def _maybe_commit(self) -> None:
        if self._tx_depth == 0:
            self._conn.commit()

    @contextmanager
    def transaction(self, *, immediate: bool = False, read_snapshot: bool = False):
        """Open a transaction or nested savepoint.

        ``immediate`` remains accepted for legacy callers. PostgreSQL has no
        SQLite-style database-wide immediate writer reservation; workflows
        that need to serialize a logical key take a scoped advisory or row lock.
        """
        sp_name = None
        if self._tx_depth == 0:
            if read_snapshot:
                self._conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            else:
                self._conn.execute("BEGIN")
        else:
            sp_name = f"sp_{self._tx_depth}"
            self._conn.execute(f"SAVEPOINT {sp_name}")
        self._tx_depth += 1
        try:
            yield
        except Exception:
            self._tx_depth -= 1
            if sp_name is None:
                self._conn.rollback()
            else:
                self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            raise
        else:
            self._tx_depth -= 1
            if sp_name is None:
                self._conn.commit()
            else:
                self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")

    def _lock_postgres_key(self, namespace: str, key: str) -> None:
        """Serialize mutations for one absent-or-present logical key."""
        if not self._schema_only:
            self._conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                (f"{namespace}:{key}",),
            )

    def _migrate_catalog_items(self) -> None:
        if self._schema_only:
            existing = {
                str(row[1])
                for row in self._conn.execute("PRAGMA table_info(catalog_items)").fetchall()
            }
        else:
            existing = self._conn.table_columns("catalog_items")

        # Map legacy columns into the unified schema without dropping data.
        if "sha256" in existing and "file_sha256" in existing:
            self._conn.execute("""
                UPDATE catalog_items
                SET sha256 = file_sha256
                WHERE (sha256 IS NULL OR sha256 = '') AND file_sha256 IS NOT NULL
                """)
        if "pipeline_version" in existing:
            if "extractor_version" in existing:
                self._conn.execute("""
                    UPDATE catalog_items
                    SET pipeline_version = extractor_version
                    WHERE (pipeline_version IS NULL OR pipeline_version = '')
                      AND extractor_version IS NOT NULL
                    """)
            if "catalog_version" in existing:
                self._conn.execute("""
                    UPDATE catalog_items
                    SET pipeline_version = catalog_version
                    WHERE (pipeline_version IS NULL OR pipeline_version = '')
                      AND catalog_version IS NOT NULL
                    """)
        if "keywords" in existing and "keywords_json" in existing:
            self._conn.execute("""
                UPDATE catalog_items
                SET keywords = keywords_json
                WHERE (keywords IS NULL OR keywords = '') AND keywords_json IS NOT NULL
                """)
        self._schema_commit()

    def close(self) -> None:
        self._conn.close()

    # -----------------------------
    # Auth tokens (public deployments)
    # -----------------------------

    def get_auth_token_by_id(self, token_id: int) -> AuthTokenRecord | None:
        cur = self._conn.execute(
            """
            SELECT id, subject, group_name, is_active, created_at, last_used_at, revoked_at, expires_at, token_type
            FROM auth_tokens
            WHERE id = ?
            """,
            (int(token_id),),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "subject": row[1],
            "group_name": canonical_token_group(row[2]),
            "is_active": bool(row[3]),
            "created_at": row[4],
            "last_used_at": row[5],
            "revoked_at": row[6],
            "expires_at": row[7],
            "token_type": row[8],
        }

    def get_auth_token_by_hash(self, token_hash: str) -> AuthTokenRecord | None:
        cur = self._conn.execute(
            """
            SELECT id, subject, group_name, is_active, created_at, last_used_at, revoked_at, expires_at, token_type
            FROM auth_tokens
            WHERE token_hash = ?
            """,
            (str(token_hash),),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "subject": row[1],
            "group_name": canonical_token_group(row[2]),
            "is_active": bool(row[3]),
            "created_at": row[4],
            "last_used_at": row[5],
            "revoked_at": row[6],
            "expires_at": row[7],
            "token_type": row[8],
        }

    def list_auth_tokens(self) -> list[AuthTokenRecord]:
        cur = self._conn.execute("""
            SELECT id, subject, group_name, is_active, created_at, last_used_at, revoked_at, expires_at, token_type
            FROM auth_tokens
            ORDER BY id DESC
            """)
        out: list[AuthTokenRecord] = []
        for row in cur.fetchall():
            out.append(
                {
                    "id": row[0],
                    "subject": row[1],
                    "group_name": canonical_token_group(row[2]),
                    "is_active": bool(row[3]),
                    "created_at": row[4],
                    "last_used_at": row[5],
                    "revoked_at": row[6],
                    "expires_at": row[7],
                    "token_type": row[8],
                }
            )
        return out

    def create_auth_token(
        self,
        *,
        subject: str,
        group_name: str,
        token_hash: str,
        expires_at: str | None = None,
        token_type: str = "standard",
    ) -> int:
        ts = self.now()
        cur = self._conn.execute(
            """
            INSERT INTO auth_tokens (subject, group_name, token_hash, is_active, created_at, expires_at, token_type)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            RETURNING id
            """,
            (str(subject), str(group_name), str(token_hash), ts, expires_at, token_type),
        )
        token_id = int(cur.fetchone()[0])
        self._maybe_commit()
        return token_id

    def upsert_auth_token_by_hash(
        self,
        *,
        subject: str,
        group_name: str,
        token_hash: str,
        is_active: bool = True,
    ) -> int:
        ts = self.now()
        self._conn.execute(
            """
            INSERT INTO auth_tokens (subject, group_name, token_hash, is_active, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(token_hash) DO UPDATE SET
                subject=excluded.subject,
                group_name=excluded.group_name,
                is_active=excluded.is_active
            """,
            (str(subject), str(group_name), str(token_hash), 1 if is_active else 0, ts),
        )
        self._maybe_commit()
        # Fetch id
        token = self.get_auth_token_by_hash(token_hash)
        if not token:
            raise RuntimeError("Failed to upsert auth token")
        return int(token["id"])

    def revoke_auth_token(self, token_id: int) -> bool:
        ts = self.now()
        cur = self._conn.execute(
            """
            UPDATE auth_tokens
            SET is_active = 0,
                revoked_at = ?
            WHERE id = ?
            """,
            (ts, int(token_id)),
        )
        self._maybe_commit()
        return cur.rowcount > 0

    def touch_auth_token_last_used(self, token_id: int) -> None:
        ts = self.now()
        self._conn.execute(
            "UPDATE auth_tokens SET last_used_at = ? WHERE id = ?",
            (ts, int(token_id)),
        )
        self._maybe_commit()

    # ---------------------------------------------------------------------------
    # LLM provider API token management
    # ---------------------------------------------------------------------------

    _LLM_TOKEN_COLS = (
        "id",
        "provider",
        "category",
        "instance_id",
        "label",
        "is_default",
        "api_key_encrypted",
        "api_base_url",
        "status",
        "created_at",
        "updated_at",
        "notes",
    )

    def upsert_llm_provider(
        self,
        provider: str,
        api_key_encrypted: str,
        base_url: str | None = None,
        notes: str | None = None,
        category: str = "llm",
        *,
        instance_id: str = "default",
        label: str | None = None,
        is_default: bool = True,
    ) -> int:
        """Insert or update an LLM provider API token instance."""
        ts = self.now()
        normalized_instance = str(instance_id or "default").strip() or "default"
        normalized_label = str(label or "").strip() or f"{provider} ({category})"
        if is_default:
            self._conn.execute(
                "UPDATE api_tokens SET is_default = 0, updated_at = ? WHERE provider=? AND category=?",
                (ts, provider, category),
            )
        self._conn.execute(
            """
            INSERT INTO api_tokens
                (provider, category, instance_id, label, is_default, api_key_encrypted, api_base_url, status, created_at, updated_at, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            ON CONFLICT(provider, category, instance_id) DO UPDATE SET
                label = excluded.label,
                is_default = excluded.is_default,
                api_key_encrypted = excluded.api_key_encrypted,
                api_base_url = excluded.api_base_url,
                notes = excluded.notes,
                updated_at = excluded.updated_at,
                status = excluded.status
            """,
            (
                provider,
                category,
                normalized_instance,
                normalized_label,
                1 if is_default else 0,
                api_key_encrypted,
                base_url,
                ts,
                ts,
                notes,
            ),
        )
        row = self._conn.execute(
            "SELECT id FROM api_tokens WHERE provider=? AND category=? AND instance_id=?",
            (provider, category, normalized_instance),
        ).fetchone()
        self._maybe_commit()
        return int(row[0]) if row else 0

    def get_llm_provider(
        self, provider: str, category: str = "llm", instance_id: str | None = None
    ) -> dict | None:
        """Get a single LLM provider record, defaulting to the default instance."""
        if instance_id:
            cur = self._conn.execute(
                "SELECT id, provider, category, instance_id, label, is_default, api_key_encrypted, api_base_url, status, "
                "created_at, updated_at, notes FROM api_tokens WHERE provider=? AND category=? AND instance_id=?",
                (provider, category, instance_id),
            )
        else:
            cur = self._conn.execute(
                "SELECT id, provider, category, instance_id, label, is_default, api_key_encrypted, api_base_url, status, "
                "created_at, updated_at, notes FROM api_tokens WHERE provider=? AND category=? "
                "ORDER BY is_default DESC, updated_at DESC, id DESC LIMIT 1",
                (provider, category),
            )
        row = cur.fetchone()
        if row is None:
            return None
        return dict(zip(self._LLM_TOKEN_COLS, row))

    def list_llm_providers(self, category: str = "llm") -> list[dict]:
        """List all LLM provider records for the given category."""
        cur = self._conn.execute(
            "SELECT id, provider, category, instance_id, label, is_default, api_key_encrypted, api_base_url, status, "
            "created_at, updated_at, notes FROM api_tokens WHERE category=? "
            "ORDER BY provider, is_default DESC, updated_at DESC, id DESC",
            (category,),
        )
        return [dict(zip(self._LLM_TOKEN_COLS, row)) for row in cur.fetchall()]

    def delete_llm_provider(
        self, provider: str, category: str = "llm", instance_id: str | None = None
    ) -> bool:
        """Delete an LLM provider record."""
        if instance_id:
            cur = self._conn.execute(
                "DELETE FROM api_tokens WHERE provider=? AND category=? AND instance_id=?",
                (provider, category, instance_id),
            )
        else:
            cur = self._conn.execute(
                "DELETE FROM api_tokens WHERE provider=? AND category=?",
                (provider, category),
            )
        self._maybe_commit()
        return cur.rowcount > 0

    def file_exists_by_hash(self, sha256: str) -> bool:
        """Check if a file with the given hash already exists in the database.

        Args:
            sha256: The SHA256 hash of the file content.

        Returns:
            True if a file with this hash exists, False otherwise.
        """
        cur = self._conn.execute("SELECT 1 FROM blobs WHERE sha256 = ?", (sha256,))
        if cur.fetchone():
            return True

        # Also check files table as fallback
        cur = self._conn.execute("SELECT 1 FROM files WHERE sha256 = ?", (sha256,))
        return cur.fetchone() is not None

    def now(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def file_exists(self, url: str) -> bool:
        cur = self._conn.execute("SELECT 1 FROM files WHERE url = ? LIMIT 1", (url,))
        return cur.fetchone() is not None

    def get_file_by_url(self, url: str) -> dict | None:
        """Get file record by URL.

        Args:
            url: File URL

        Returns:
            File record dict or None if not found
        """
        cur = self._conn.execute("SELECT * FROM files WHERE url = ? LIMIT 1", (url,))
        row = cur.fetchone()
        if not row:
            return None

        columns = [desc[0] for desc in cur.description]
        return dict(zip(columns, row))

    def get_file_by_sha256(self, sha256: str) -> dict | None:
        """Get file record by SHA256 hash.

        Args:
            sha256: File SHA256 hash

        Returns:
            File record dict or None if not found
        """
        cur = self._conn.execute("SELECT * FROM files WHERE sha256 = ? LIMIT 1", (sha256,))
        row = cur.fetchone()
        if not row:
            return None

        columns = [desc[0] for desc in cur.description]
        return dict(zip(columns, row))

    def get_file_ids_by_url_sha256(self, digests: set[str]) -> dict[str, int]:
        """Resolve URL identity digests to unique, non-deleted file IDs."""
        requested = set(digests)
        if not requested:
            return {}

        # ponytail: one file-table scan per response; index URL digests if polling cost matters.
        matches: dict[str, tuple[int, bool]] = {}
        counts: dict[str, int] = {}
        for file_id, url, deleted_at in self._conn.execute(
            "SELECT id, url, deleted_at FROM files WHERE url IS NOT NULL"
        ):
            digest = hashlib.sha256(str(url).encode("utf-8")).hexdigest()
            if digest not in requested:
                continue
            counts[digest] = counts.get(digest, 0) + 1
            if counts[digest] == 1:
                matches[digest] = (int(file_id), not bool(deleted_at))

        return {
            digest: file_id
            for digest, (file_id, active) in matches.items()
            if active and counts[digest] == 1
        }

    @staticmethod
    def _canonical_ready_data_keywords(raw: object) -> str:
        """Canonicalize keywords exactly as the ready-data builder consumes them."""
        text = str(raw or "").strip()
        if not text:
            values: object = []
        elif text.startswith("["):
            try:
                values = json.loads(text)
            except json.JSONDecodeError:
                values = [part.strip() for part in text.split(",") if part.strip()]
        else:
            values = [part.strip() for part in text.split(",") if part.strip()]
        return json.dumps(
            values,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def _ready_data_builder_metadata_snapshot(self, file_url: str) -> tuple[object, ...]:
        """Return one file's canonical builder-visible Catalog/file metadata."""
        row = self._conn.execute(
            """
            SELECT c.status, f.title, c.category, c.summary, c.keywords,
                   c.markdown_content, c.rag_chunk_count,
                   f.source_site, f.published_time
            FROM catalog_items c
            LEFT JOIN files f ON f.url = c.file_url
            WHERE c.file_url = ?
            LIMIT 1
            """,
            (file_url,),
        ).fetchone()
        if not row or row[0] != "ok":
            return ("inactive",)
        return (
            "ok",
            row[1] or file_url,
            row[2] or "general",
            row[3] or "",
            self._canonical_ready_data_keywords(row[4]),
            str(row[5] or ""),
            row[6] or 0,
            row[7] or "",
            row[8] or "",
        )

    def _ready_data_metadata_affected_kb_ids(self, file_url: str) -> tuple[str, ...]:
        if not self._table_exists("rag_knowledge_bases") or not self._table_exists("rag_kb_files"):
            return ()
        rows = self._conn.execute(
            """
            SELECT DISTINCT kb.kb_id
            FROM rag_kb_files kf
            JOIN rag_knowledge_bases kb ON kb.kb_id = kf.kb_id
            WHERE kf.file_url = ?
            ORDER BY kb.kb_id
            """,
            (file_url,),
        ).fetchall()
        return tuple(str(row[0]) for row in rows if row[0])

    def _mark_ready_data_builder_metadata_change(
        self,
        *,
        file_url: str,
        before: tuple[object, ...],
        explicit_deletion: bool = False,
    ) -> tuple[str, ...]:
        """Compare canonical snapshots and mark each affected KB at most once."""
        after = self._ready_data_builder_metadata_snapshot(file_url)
        if before == after:
            return ()
        before_ok = before[0] == "ok"
        after_ok = after[0] == "ok"
        if explicit_deletion and not after_ok:
            reason = "source_deleted"
        elif after_ok:
            reason = "metadata_updated"
        elif before_ok:
            reason = "source_invalidated"
        else:
            return ()
        kb_ids = self._ready_data_metadata_affected_kb_ids(file_url)
        for kb_id in kb_ids:
            self.mark_agentic_ready_source_event_for_kb(kb_id=kb_id, reason=reason)
        return kb_ids

    def _source_key_for_write(self, url: str, sha256: str, raw_source: str) -> str | None:
        if self._schema_only:
            return None
        key = resolve_source(self._conn, url=url, raw_source=raw_source, raw_sha256=sha256)
        row = self._conn.execute(
            "SELECT 1 FROM canonical_sources WHERE source_key = ?", (key,)
        ).fetchone()
        return key if row else None

    def _project_source(self, row: dict) -> dict:
        if self._schema_only:
            return row
        identity = self._conn.execute(
            "SELECT sha256, source_site FROM files WHERE url = ?", (row["url"],)
        ).fetchone()
        digest = identity[0] if identity else row.get("sha256")
        raw_source = identity[1] if identity else row.get("source_site")
        key = resolve_source(self._conn, url=row["url"], raw_source=raw_source, raw_sha256=digest)
        return {
            **row,
            **source_fields(self._conn, key),
            "source_override_key": source_override_key(
                self._conn, url=row["url"], raw_sha256=digest
            ),
        }

    def insert_file(
        self,
        url: str,
        sha256: str,
        title: str | None,
        source_site: str,
        source_page_url: str | None,
        original_filename: str | None,
        local_path: str,
        bytes: int | None,
        content_type: str | None,
        last_modified: str | None = None,
        etag: str | None = None,
        published_time: str | None = None,
    ) -> None:
        """Insert a new file record (raises error if URL exists).

        Args:
            url: File URL
            sha256: SHA256 hash
            title: File title
            source_site: Source site name
            source_page_url: URL of the page where file was found
            original_filename: Original filename
            local_path: Path to downloaded file
            bytes: File size in bytes
            content_type: Content type
            last_modified: Last modified timestamp
            etag: ETag header value
            published_time: Published time
        """
        # Note: Parameter 'bytes' shadows built-in, but this is intentional
        # to match the database column name 'bytes' for consistency
        with self.transaction(immediate=True):
            self._lock_postgres_key("file", url)
            before = self._ready_data_builder_metadata_snapshot(url)
            ts = self.now()
            self._conn.execute(
                """
                INSERT INTO files (
                    url, sha256, title, source_site, source_page_url, original_filename,
                    local_path, bytes, content_type, last_modified, etag, published_time,
                    first_seen, last_seen, crawl_time
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    sha256,
                    title,
                    source_site,
                    source_page_url,
                    original_filename,
                    local_path,
                    bytes,
                    content_type,
                    last_modified,
                    etag,
                    published_time,
                    ts,
                    ts,
                    ts,
                ),
            )
            if not self._schema_only:
                self._conn.execute(
                    "UPDATE files SET source_key = ? WHERE url = ?",
                    (self._source_key_for_write(url, sha256, source_site), url),
                )
            self._mark_ready_data_builder_metadata_change(file_url=url, before=before)

    def upsert_file(
        self,
        url: str,
        sha256: str,
        title: str | None,
        source_site: str,
        source_page_url: str | None,
        original_filename: str | None,
        local_path: str,
        bytes_size: int | None,
        content_type: str | None,
        last_modified: str | None,
        etag: str | None,
        published_time: str | None,
        content_kind: str = "file",
    ) -> None:
        with self.transaction(immediate=True):
            self._lock_postgres_key("file", url)
            before = self._ready_data_builder_metadata_snapshot(url)
            old = (
                self._conn.execute(
                    "SELECT sha256, source_key, published_time FROM files WHERE url = ?", (url,)
                ).fetchone()
                if not self._schema_only
                else None
            )
            if old and (old[0] != sha256 or old[2] != published_time):
                self.preserve_legacy_weekly_dates(url)
            if old and old[0] != sha256 and self._conn.table_exists("report_material_versions"):
                from ai_actuarial.report_material_site import preserve_replaced_site_version

                preserve_replaced_site_version(self, url, old[0], sha256)
            ts = self.now()
            self._conn.execute(
                """
                INSERT INTO files (
                    url, sha256, title, source_site, source_page_url, original_filename,
                    local_path, bytes, content_type, last_modified, etag, published_time,
                    first_seen, last_seen, crawl_time, content_kind
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    sha256=excluded.sha256,
                    title=excluded.title,
                    source_site=excluded.source_site,
                    source_page_url=excluded.source_page_url,
                    original_filename=excluded.original_filename,
                    local_path=excluded.local_path,
                    bytes=excluded.bytes,
                    content_type=excluded.content_type,
                    last_modified=excluded.last_modified,
                    etag=excluded.etag,
                    published_time=excluded.published_time,
                    content_kind=excluded.content_kind,
                    last_seen=excluded.last_seen,
                    crawl_time=excluded.crawl_time
                """,
                (
                    url,
                    sha256,
                    title,
                    source_site,
                    source_page_url,
                    original_filename,
                    local_path,
                    bytes_size,
                    content_type,
                    last_modified,
                    etag,
                    published_time,
                    ts,
                    ts,
                    ts,
                    content_kind,
                ),
            )
            if not self._schema_only:
                key = (
                    old[1]
                    if old and old[0] == sha256 and old[1] is not None
                    else self._source_key_for_write(url, sha256, source_site)
                )
                self._conn.execute("UPDATE files SET source_key = ? WHERE url = ?", (key, url))
            self._mark_ready_data_builder_metadata_change(file_url=url, before=before)

    def save_manifest_raw(
        self,
        manifest_id: str,
        schema_version: str,
        source_id: str,
        run_id: str,
        manifest_json: str,
    ) -> None:
        """Store the raw manifest JSON verbatim for provenance and replay."""
        ts = self.now()
        self._conn.execute(
            """
            INSERT INTO manifest_raw (
                manifest_id, schema_version, source_id, run_id, manifest_json, ingested_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(manifest_id) DO UPDATE SET
                schema_version=excluded.schema_version,
                source_id=excluded.source_id,
                run_id=excluded.run_id,
                manifest_json=excluded.manifest_json,
                ingested_at=excluded.ingested_at
            """,
            (manifest_id, schema_version, source_id, run_id, manifest_json, ts),
        )
        self._maybe_commit()

    # --- #179 pipeline state machine ---

    def create_pipeline_run(
        self,
        run_id: str,
        *,
        correlation_id: str = "",
        source_type: str = "",
    ) -> None:
        """Create a new pipeline run in the 'pending' state."""
        ts = self.now()
        self._conn.execute(
            """
            INSERT INTO pipeline_run (
                run_id, correlation_id, source_type, status, watermark, created_at, updated_at
            )
            VALUES (?, ?, ?, 'pending', '', ?, ?)
            """,
            (run_id, correlation_id, source_type, ts, ts),
        )
        self._maybe_commit()

    def start_pipeline_run(self, run_id: str) -> None:
        """Mark a run as running, stamping started_at only the first time."""
        ts = self.now()
        self._conn.execute(
            """
            UPDATE pipeline_run
            SET status = 'running', started_at = COALESCE(started_at, ?), updated_at = ?
            WHERE run_id = ?
            """,
            (ts, ts, run_id),
        )
        self._maybe_commit()

    def claim_pipeline_run(
        self,
        run_id: str,
        *,
        lease_owner: str,
        lease_ttl_seconds: int = 3600,
    ) -> bool:
        """Atomically claim the run-level lease for ``lease_owner``.

        The claim succeeds only when the run is resumable (any non-'succeeded'
        status, including a prior 'failed' attempt) and not currently held by a
        live owner (its lease is absent or expired). Uses a single conditional
        UPDATE for claim fencing: two concurrent claims for the same run can
        only produce one row update. Returns True on a successful claim.
        """
        now = self.now()
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=lease_ttl_seconds)).isoformat()
        cursor = self._conn.execute(
            """
            UPDATE pipeline_run
            SET lease_owner = ?, lease_expires_at = ?, updated_at = ?
            WHERE run_id = ?
              AND status != 'succeeded'
              AND (
                  lease_owner IS NULL OR lease_owner = ''
                  OR lease_expires_at IS NULL OR lease_expires_at < ?
              )
            """,
            (lease_owner, expires_at, now, run_id, now),
        )
        self._maybe_commit()
        return cursor.rowcount == 1

    def release_pipeline_lease(self, run_id: str, *, lease_owner: str) -> None:
        """Clear the run-level lease, but only if it is still held by ``lease_owner``."""
        self._conn.execute(
            """
            UPDATE pipeline_run
            SET lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
            WHERE run_id = ? AND lease_owner = ?
            """,
            (self.now(), run_id, lease_owner),
        )
        self._maybe_commit()

    def update_pipeline_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        watermark: str | None = None,
        error: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        """Update only the provided run fields."""
        fields: list[str] = []
        values: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if watermark is not None:
            fields.append("watermark = ?")
            values.append(watermark)
        if error is not None:
            fields.append("error = ?")
            values.append(error)
        if finished_at is not None:
            fields.append("finished_at = ?")
            values.append(finished_at)
        if not fields:
            return
        fields.append("updated_at = ?")
        values.append(self.now())
        values.append(run_id)
        self._conn.execute(f"UPDATE pipeline_run SET {', '.join(fields)} WHERE run_id = ?", values)
        self._maybe_commit()

    def get_pipeline_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT run_id, correlation_id, source_type, status, watermark,
                   lease_owner, lease_expires_at, started_at, finished_at, error,
                   created_at, updated_at
            FROM pipeline_run WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        keys = (
            "run_id",
            "correlation_id",
            "source_type",
            "status",
            "watermark",
            "lease_owner",
            "lease_expires_at",
            "started_at",
            "finished_at",
            "error",
            "created_at",
            "updated_at",
        )
        return dict(zip(keys, row))

    def list_unfinished_pipeline_runs(self) -> list[dict[str, Any]]:
        """Return runs that have not reached a terminal state (for resume)."""
        rows = self._conn.execute("""
            SELECT run_id, correlation_id, source_type, status, watermark,
                   lease_owner, lease_expires_at, started_at, finished_at, error,
                   created_at, updated_at
            FROM pipeline_run
            WHERE status IN ('pending', 'running')
            ORDER BY created_at
            """).fetchall()
        keys = (
            "run_id",
            "correlation_id",
            "source_type",
            "status",
            "watermark",
            "lease_owner",
            "lease_expires_at",
            "started_at",
            "finished_at",
            "error",
            "created_at",
            "updated_at",
        )
        return [dict(zip(keys, row)) for row in rows]

    def upsert_pipeline_stage(
        self,
        run_id: str,
        stage_name: str,
        *,
        stage_order: int,
        options_json: str = "{}",
        status: str = "pending",
        started_at: str | None = None,
    ) -> None:
        """Insert a stage row, or reset it to a clean pending state on conflict."""
        ts = self.now()
        self._conn.execute(
            """
            INSERT INTO pipeline_stage (
                run_id, stage_name, stage_order, options_json, status,
                checkpoint_json, retry_count, committed_artifacts_json, error,
                started_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, '{}', 0, '[]', '', ?, ?)
            ON CONFLICT(run_id, stage_name) DO UPDATE SET
                stage_order = excluded.stage_order,
                options_json = excluded.options_json,
                status = excluded.status,
                checkpoint_json = '{}',
                retry_count = 0,
                committed_artifacts_json = '[]',
                error = '',
                started_at = excluded.started_at,
                finished_at = NULL,
                updated_at = excluded.updated_at
            """,
            (run_id, stage_name, stage_order, options_json, status, started_at, ts),
        )
        self._maybe_commit()

    def update_pipeline_stage(
        self,
        run_id: str,
        stage_name: str,
        *,
        status: str | None = None,
        checkpoint_json: str | None = None,
        committed_artifacts_json: str | None = None,
        error: str | None = None,
        retry_count: int | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        """Update only the provided stage fields."""
        fields: list[str] = []
        values: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if checkpoint_json is not None:
            fields.append("checkpoint_json = ?")
            values.append(checkpoint_json)
        if committed_artifacts_json is not None:
            fields.append("committed_artifacts_json = ?")
            values.append(committed_artifacts_json)
        if error is not None:
            fields.append("error = ?")
            values.append(error)
        if retry_count is not None:
            fields.append("retry_count = ?")
            values.append(retry_count)
        if started_at is not None:
            fields.append("started_at = ?")
            values.append(started_at)
        if finished_at is not None:
            fields.append("finished_at = ?")
            values.append(finished_at)
        if not fields:
            return
        fields.append("updated_at = ?")
        values.append(self.now())
        values.extend((run_id, stage_name))
        self._conn.execute(
            f"UPDATE pipeline_stage SET {', '.join(fields)} WHERE run_id = ? AND stage_name = ?",
            values,
        )
        self._maybe_commit()

    def get_pipeline_stages(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT run_id, stage_name, stage_order, options_json, status,
                   checkpoint_json, retry_count, committed_artifacts_json, error,
                   started_at, finished_at, updated_at
            FROM pipeline_stage WHERE run_id = ? ORDER BY stage_order
            """,
            (run_id,),
        ).fetchall()
        keys = (
            "run_id",
            "stage_name",
            "stage_order",
            "options_json",
            "status",
            "checkpoint_json",
            "retry_count",
            "committed_artifacts_json",
            "error",
            "started_at",
            "finished_at",
            "updated_at",
        )
        return [dict(zip(keys, row)) for row in rows]

    def create_child_run(
        self,
        child_run_id: str,
        parent_run_id: str,
        *,
        correlation_id: str = "",
    ) -> None:
        """Create a child run linked to a parent pipeline run."""
        ts = self.now()
        self._conn.execute(
            """
            INSERT INTO child_run (
                child_run_id, parent_run_id, correlation_id, status, partial, error, created_at, updated_at
            )
            VALUES (?, ?, ?, 'pending', 0, '', ?, ?)
            """,
            (child_run_id, parent_run_id, correlation_id, ts, ts),
        )
        self._maybe_commit()

    def update_child_run(
        self,
        child_run_id: str,
        *,
        status: str | None = None,
        partial: int | None = None,
        error: str | None = None,
    ) -> None:
        """Update only the provided child-run fields."""
        fields: list[str] = []
        values: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if partial is not None:
            fields.append("partial = ?")
            values.append(partial)
        if error is not None:
            fields.append("error = ?")
            values.append(error)
        if not fields:
            return
        fields.append("updated_at = ?")
        values.append(self.now())
        values.append(child_run_id)
        self._conn.execute(
            f"UPDATE child_run SET {', '.join(fields)} WHERE child_run_id = ?", values
        )
        self._maybe_commit()

    def get_child_runs(self, parent_run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT child_run_id, parent_run_id, correlation_id, status, partial,
                   error, created_at, updated_at
            FROM child_run WHERE parent_run_id = ? ORDER BY created_at
            """,
            (parent_run_id,),
        ).fetchall()
        keys = (
            "child_run_id",
            "parent_run_id",
            "correlation_id",
            "status",
            "partial",
            "error",
            "created_at",
            "updated_at",
        )
        return [dict(zip(keys, row)) for row in rows]

    def mark_page_seen(self, url: str) -> None:
        ts = self.now()
        self._conn.execute(
            """
            INSERT INTO pages (url, last_seen)
            VALUES (?, ?)
            ON CONFLICT(url) DO UPDATE SET last_seen=excluded.last_seen
            """,
            (url, ts),
        )
        self._maybe_commit()

    def export_files(self) -> list[dict]:
        cur = self._conn.execute("""
            SELECT url, sha256, title, source_site, source_page_url, original_filename,
                   local_path, bytes, content_type, last_modified, etag, published_time,
                   first_seen, last_seen, crawl_time
            FROM files
            ORDER BY last_seen DESC
            """)
        rows = cur.fetchall()
        keys = [
            "url",
            "sha256",
            "title",
            "source_site",
            "source_page_url",
            "original_filename",
            "local_path",
            "bytes",
            "content_type",
            "last_modified",
            "etag",
            "published_time",
            "first_seen",
            "last_seen",
            "crawl_time",
        ]
        return [dict(zip(keys, row)) for row in rows]

    # Allowed columns for ORDER BY to prevent SQL injection
    _ALLOWED_ORDER_COLUMNS = frozenset(
        [
            "id",
            "url",
            "sha256",
            "title",
            "source_site",
            "local_path",
            "bytes",
            "first_seen",
            "last_seen",
            "crawl_time",
        ]
    )

    # Allowed column mapping for query_files_with_catalog ORDER BY
    # Maps user-facing column names to actual SQL column references with table prefix
    _QUERY_ORDER_COLUMN_MAP = {
        "id": "f.id",
        "url": "f.url",
        "title": "f.title",
        "source_site": "f.source_site",
        "bytes": "f.bytes",
        "first_seen": "f.first_seen",
        "publication_date": "f.url",
        "last_seen": "f.last_seen",
        "crawl_time": "f.crawl_time",
    }

    def iter_files(
        self,
        site_filter: str | None,
        limit: int | None,
        offset: int = 0,
        require_local_path: bool = True,
        order_by: str = "id",
        only_changed: bool = False,
        extractor_version: str | None = None,
        include_errors: bool = False,
    ) -> list[dict]:
        # Validate order_by to prevent SQL injection
        if order_by not in self._ALLOWED_ORDER_COLUMNS:
            raise ValueError(
                f"Invalid order_by column: {order_by}. Allowed: {self._ALLOWED_ORDER_COLUMNS}"
            )

        filters: list[str] = []
        params: list[object] = []
        if require_local_path:
            filters.append("f.local_path IS NOT NULL AND f.local_path != ''")
        if site_filter:
            tokens = [t.strip().lower() for t in site_filter.split(",") if t.strip()]
            if tokens:
                like_parts = []
                for t in tokens:
                    like_parts.append("LOWER(f.source_site) LIKE ?")
                    params.append(f"%{t}%")
                    like_parts.append("LOWER(f.url) LIKE ?")
                    params.append(f"%{t}%")
                filters.append("(" + " OR ".join(like_parts) + ")")
        join = ""
        if only_changed:
            if not extractor_version:
                raise ValueError("extractor_version is required when only_changed is True")
            join = "LEFT JOIN catalog_items c ON c.file_url = f.url"
            clause = "c.file_url IS NULL OR c.sha256 != f.sha256 OR c.pipeline_version != ?"
            if include_errors:
                clause += " OR c.status IS NULL OR c.status != 'ok'"
            filters.append(f"({clause})")
            params.append(extractor_version)
        where = f"WHERE {' AND '.join(filters)}" if filters else ""
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        cur = self._conn.execute(
            f"""
            SELECT f.url AS url,
                   f.sha256 AS sha256,
                   f.title AS title,
                   f.source_site AS source_site,
                   f.source_page_url AS source_page_url,
                   f.original_filename AS original_filename,
                   f.local_path AS local_path,
                   f.bytes AS bytes,
                   f.content_type AS content_type,
                   f.last_modified AS last_modified,
                   f.etag AS etag,
                   f.published_time AS published_time,
                   f.first_seen AS first_seen,
                   f.last_seen AS last_seen,
                   f.crawl_time AS crawl_time
            FROM files f
            {join}
            {where}
            ORDER BY f.{order_by}
            {limit_clause}
            """,
            tuple(params),
        )
        rows = cur.fetchall()
        keys = [
            "url",
            "sha256",
            "title",
            "source_site",
            "source_page_url",
            "original_filename",
            "local_path",
            "bytes",
            "content_type",
            "last_modified",
            "etag",
            "published_time",
            "first_seen",
            "last_seen",
            "crawl_time",
        ]
        return [dict(zip(keys, row)) for row in rows]

    def get_blob(self, sha256: str) -> dict | None:
        cur = self._conn.execute(
            "SELECT sha256, canonical_path, bytes, content_type FROM blobs WHERE sha256 = ?",
            (sha256,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "sha256": row[0],
            "canonical_path": row[1],
            "bytes": row[2],
            "content_type": row[3],
        }

    def upsert_blob(
        self,
        sha256: str,
        canonical_path: str,
        bytes_size: int | None,
        content_type: str | None,
    ) -> None:
        ts = self.now()
        self._conn.execute(
            """
            INSERT INTO blobs (sha256, canonical_path, bytes, content_type, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                canonical_path=excluded.canonical_path,
                bytes=excluded.bytes,
                content_type=excluded.content_type,
                last_seen=excluded.last_seen
            """,
            (sha256, canonical_path, bytes_size, content_type, ts, ts),
        )
        self._maybe_commit()

    def upsert_catalog_item(
        self,
        item: dict,
        pipeline_version: str | None = None,
        status: str = "ok",
        error: str | None = None,
        processed_at: str | None = None,
        extractor_version: str | None = None,
    ) -> None:
        file_url = item.get("url")
        with self.transaction(immediate=True):
            self._lock_postgres_key("file", str(file_url or ""))
            before = self._ready_data_builder_metadata_snapshot(file_url)
            processed_ts = processed_at or self.now()
            updated_ts = self.now()
            effective_pipeline_version = pipeline_version or extractor_version or ""
            existing_row = self._conn.execute(
                "SELECT category, summary, keywords, bilingual_metadata_json "
                "FROM catalog_items WHERE file_url = ?",
                (file_url,),
            ).fetchone()
            requested_category = str(item.get("category") or "")
            successful_category = status.strip().lower() == "ok" and bool(
                requested_category.strip()
            )
            category = (
                requested_category if successful_category or not existing_row else existing_row[0]
            )
            summary = item.get("summary") or ""
            keywords = json.dumps(item.get("keywords") or [], ensure_ascii=False)
            bilingual_metadata_json = existing_row[3] if existing_row else None
            if existing_row and status.strip().lower() in {"error", "skipped"}:
                category = existing_row[0]
                summary = existing_row[1]
                keywords = existing_row[2]
                bilingual_metadata_json = existing_row[3]
            elif existing_row and not successful_category:
                category = existing_row[0]
                bilingual_metadata_json = existing_row[3]
            elif successful_category:
                bilingual_metadata = item.get("bilingual_metadata")
                if not isinstance(bilingual_metadata, dict):
                    bilingual_metadata = self._decode_bilingual_metadata(
                        existing_row[3] if existing_row else None
                    )
                else:
                    bilingual_metadata = dict(bilingual_metadata)
            else:
                bilingual_metadata = {}
            if successful_category and bilingual_metadata:
                bilingual_metadata_json = json.dumps(
                    with_shared_category(bilingual_metadata, category),
                    ensure_ascii=False,
                )
            if bilingual_metadata_json and bilingual_metadata_json != (
                existing_row[3] if existing_row else None
            ):

                def publication_fact(raw):
                    enrichment = self._decode_bilingual_metadata(raw).get("hub_enrichment")
                    facts = enrichment.get("date_facts") if isinstance(enrichment, dict) else None
                    return facts.get("publication_date") if isinstance(facts, dict) else None

                if publication_fact(bilingual_metadata_json) != publication_fact(
                    existing_row[3] if existing_row else None
                ):
                    self.preserve_legacy_weekly_dates(str(file_url or ""))
            self._conn.execute(
                """
                INSERT INTO catalog_items (
                    file_url, sha256, pipeline_version, processed_at, status, error,
                    keywords, summary, category, bilingual_metadata_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_url) DO UPDATE SET
                    sha256=excluded.sha256,
                    pipeline_version=excluded.pipeline_version,
                    processed_at=excluded.processed_at,
                    status=excluded.status,
                    error=excluded.error,
                    keywords=excluded.keywords,
                    summary=excluded.summary,
                    category=excluded.category,
                    bilingual_metadata_json=COALESCE(excluded.bilingual_metadata_json, catalog_items.bilingual_metadata_json),
                    updated_at=excluded.updated_at
                """,
                (
                    file_url,
                    item.get("sha256"),
                    effective_pipeline_version,
                    processed_ts,
                    status,
                    error,
                    keywords,
                    summary,
                    category,
                    bilingual_metadata_json,
                    updated_ts,
                ),
            )
            self._mark_ready_data_builder_metadata_change(
                file_url=file_url,
                before=before,
                explicit_deletion=str(status or "").strip().lower() == "deleted",
            )

    def write_last_run(self, output_path: str, items: Iterable[dict]) -> None:
        Path(os.path.dirname(output_path)).mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(list(items), f, ensure_ascii=False, indent=2)

    def get_file_count(
        self, require_local: bool = True, *, exclude_urls: Iterable[str] = ()
    ) -> int:
        """Get count of files in the database.

        Args:
            require_local: Only count files with local_path set

        Returns:
            Number of files
        """
        filters = ["local_path IS NOT NULL AND local_path != ''"] if require_local else []
        params: tuple[str, ...] = ()
        exclusion, excluded = _exclude_urls(exclude_urls, "url")
        if exclusion:
            filters.append(exclusion)
            params = excluded
        where = f" WHERE {' AND '.join(filters)}" if filters else ""
        cur = self._conn.execute(f"SELECT COUNT(*) FROM files{where}", params)
        return cur.fetchone()[0]

    def get_cataloged_count(self, *, exclude_urls: Iterable[str] = ()) -> int:
        """Get count of successfully cataloged items.

        Returns:
            Number of cataloged items with status='ok'
        """
        exclusion, excluded = _exclude_urls(exclude_urls, "file_url")
        where = "status = 'ok'" + (f" AND {exclusion}" if exclusion else "")
        cur = self._conn.execute(f"SELECT COUNT(*) FROM catalog_items WHERE {where}", excluded)
        return cur.fetchone()[0]

    def get_sources_count(self, *, exclude_urls: Iterable[str] = ()) -> int:
        if self._schema_only:
            return 0
        exclusion, params = _exclude_urls(exclude_urls, "f.url")
        where = _VISIBLE_SOURCE_FILE + (f" AND {exclusion}" if exclusion else "")
        row = self._conn.execute(
            f"SELECT COUNT(DISTINCT {JOINED_SOURCE_KEY}) FROM files f {SOURCE_JOIN} WHERE {where}",
            params,
        ).fetchone()
        return row[0]

    def _excluded_source_filter(
        self, sources: Iterable[str], *, source_column: str | None = None
    ) -> tuple[str, tuple[str, ...]]:
        sources = tuple(dict.fromkeys(source for source in sources if source))
        if not sources:
            return "", ()
        if self._schema_only:
            keys = tuple(source.strip().lower() for source in sources)
            column = "lower(trim(COALESCE(f.source_site, '')))"
        else:
            keys = tuple(
                key for source in sources if (key := resolve_bookmark(self._conn, source)[0])
            )
            column = source_column or source_sql()
        return _exclude_urls(keys, column)

    def get_source_options(
        self,
        *,
        exclude_urls: Iterable[str] = (),
        first_seen_from: str | None = None,
        first_seen_before: str | None = None,
        source: str = "",
        exclude_source: str = "",
        exclude_sources: Iterable[str] = (),
        include_empty: bool = False,
    ) -> list[dict]:
        if self._schema_only:
            return []
        exclusion, excluded = _exclude_urls(exclude_urls, "f.url")
        where = _VISIBLE_SOURCE_FILE
        where += f" AND {exclusion}" if exclusion else ""
        filters, params = _timestamp_filters("f.first_seen", first_seen_from, first_seen_before)
        if source:
            key, _ = resolve_bookmark(self._conn, source)
            if not key:
                return []
            filters.append(f"{JOINED_SOURCE_KEY} = ?")
            params.append(key)
        source_exclusion, excluded_keys = self._excluded_source_filter(
            (exclude_source, *exclude_sources), source_column=JOINED_SOURCE_KEY
        )
        if source_exclusion:
            filters.append(source_exclusion)
            params.extend(excluded_keys)
        if filters:
            where += " AND " + " AND ".join(filters)
        rows = self._conn.execute(
            f"""
            SELECT {JOINED_SOURCE_KEY} AS canonical_key, COUNT(*) FROM files f {SOURCE_JOIN}
            WHERE {where}
            GROUP BY canonical_key ORDER BY canonical_key
        """,
            (*excluded, *params),
        ).fetchall()
        if include_empty:
            counts = dict(rows)
            keys = self._conn.execute(
                "SELECT source_key FROM canonical_sources ORDER BY source_key"
            ).fetchall()
            rows = [(row[0], counts.get(row[0], 0)) for row in keys]
        options = []
        for row in rows:
            aliases = self._conn.execute(
                "SELECT alias_norm FROM source_aliases WHERE source_key = ? AND alias_kind='name' AND resolution_status='verified' ORDER BY alias_norm",
                (row[0],),
            ).fetchall()
            fields = source_fields(self._conn, row[0])
            tokens = [alias[0] for alias in aliases] + [
                fields["source_name_zh"].lower(),
                fields["source_name_en"].lower(),
            ]
            unambiguous = sorted(
                {token for token in tokens if resolve_bookmark(self._conn, token)[0] == row[0]}
            )
            options.append({**fields, "count": row[1], "aliases": unambiguous})
        return options

    def get_unique_sources(self, *, exclude_urls: Iterable[str] = ()) -> list[str]:
        return [row["source_key"] for row in self.get_source_options(exclude_urls=exclude_urls)]

    def get_unique_categories(self, *, exclude_urls: Iterable[str] = ()) -> list[str]:
        """Get list of unique categories from catalog.

        Returns:
            List of category names
        """
        exclusion, excluded = _exclude_urls(exclude_urls, "file_url")
        where = "category IS NOT NULL AND category != ''"
        where += f" AND {exclusion}" if exclusion else ""
        cur = self._conn.execute(
            f"""
            SELECT DISTINCT category 
            FROM catalog_items 
            WHERE {where}
            ORDER BY category
        """,
            excluded,
        )
        categories: set[str] = set()
        for row in cur.fetchall():
            for part in _split_visible_categories(row[0]):
                categories.add(part)
        return sorted(categories, key=lambda x: x.lower())

    def get_catalog_items_for_recategory(self) -> list[dict]:
        """Enumerate cataloged items for re-categorization.

        Returns one dict per ``status='ok'`` item with ``file_url``, ``source_sha256``, ``summary``,
        ``keywords`` (parsed list), ``category`` (raw semicolon-separated string),
        and ``title`` (from ``files`` when present). Intended for the recategory
        task, which only touches category and never re-generates summary/keywords.
        """
        rows = self._conn.execute("""
            SELECT c.file_url, c.summary, c.keywords, c.category, f.title, c.sha256
            FROM catalog_items c
            LEFT JOIN files f ON f.url = c.file_url
            WHERE c.status = 'ok'
            ORDER BY c.file_url
            """).fetchall()
        items: list[dict] = []
        for row in rows:
            keywords_raw = row[2] or ""
            try:
                keywords = json.loads(keywords_raw) if keywords_raw else []
                if not isinstance(keywords, list):
                    keywords = []
            except (TypeError, ValueError):
                keywords = []
            items.append(
                {
                    "file_url": row[0] or "",
                    "summary": row[1] or "",
                    "keywords": keywords,
                    "category": row[3] or "",
                    "title": row[4] or "",
                    "source_sha256": row[5],
                }
            )
        return items

    def update_catalog_item_category(self, file_url: str, category: str) -> None:
        """Update one catalog item's category and mark its ready-data metadata change."""
        with self.transaction(immediate=True):
            self._lock_postgres_key("file", file_url)
            before = self._ready_data_builder_metadata_snapshot(file_url)
            self._conn.execute(
                "UPDATE catalog_items SET category = ?, updated_at = CURRENT_TIMESTAMP WHERE file_url = ?",
                (category, file_url),
            )
            self._mark_ready_data_builder_metadata_change(
                file_url=file_url,
                before=before,
            )

    def get_applied_taxonomy_hash(self) -> str | None:
        """Return the last applied categories.yaml hash, or None if never applied."""
        row = self._conn.execute("SELECT applied_hash FROM taxonomy_state WHERE id = 1").fetchone()
        return None if row is None else row[0]

    def get_applied_taxonomy_categories(self) -> list[str] | None:
        """Return the category set recorded as applied, or None if never recorded."""
        row = self._conn.execute(
            "SELECT applied_categories FROM taxonomy_state WHERE id = 1"
        ).fetchone()
        if row is None or row[0] is None:
            return None
        try:
            parsed = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
        return None

    def set_applied_taxonomy_hash(
        self, applied_hash: str, applied_categories: list[str] | None = None
    ) -> None:
        """Record the categories.yaml hash (and category set) as applied.

        Single-row upsert. ``applied_categories`` records the exact category set
        that this hash corresponds to, so re-categorization can diff the next
        change against the *applied* taxonomy (idempotent) rather than against the
        mutable current DB contents.
        """
        categories_json = (
            json.dumps(sorted(applied_categories), ensure_ascii=False)
            if applied_categories is not None
            else None
        )
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO taxonomy_state (id, applied_hash, applied_categories, applied_at)
                VALUES (1, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    applied_hash = excluded.applied_hash,
                    applied_categories = excluded.applied_categories,
                    applied_at = excluded.applied_at
                """,
                (applied_hash, categories_json),
            )

    def current_taxonomy_hash(self) -> str:
        """Hash of the current categories.yaml taxonomy content.

        A missing or empty config yields a stable sentinel hash rather than
        raising, so the catalog block and the reminder never crash on a
        misconfigured taxonomy file.
        """
        from ai_actuarial.shared_runtime import get_categories_config_path
        from ai_actuarial.utils import load_category_config, taxonomy_hash

        try:
            config = load_category_config(get_categories_config_path())
        except FileNotFoundError:
            config = None
        return taxonomy_hash(config if isinstance(config, dict) else {})

    def current_taxonomy_categories(self) -> list[str]:
        """Return the category names in the current categories.yaml taxonomy."""
        from ai_actuarial.shared_runtime import get_categories_config_path
        from ai_actuarial.utils import load_category_config

        try:
            config = load_category_config(get_categories_config_path())
        except FileNotFoundError:
            config = {}
        categories = config.get("categories") if isinstance(config, dict) else {}
        if not isinstance(categories, dict):
            return []
        return sorted(str(name) for name in categories)

    def _seed_taxonomy_state_if_empty(self) -> None:
        """Establish the baseline applied hash (and category set) on first run.

        Before any re-categorization has ever run, the on-disk taxonomy is what
        classified the existing catalog items, so seed applied_hash = current
        hash and applied_categories = current categories. This prevents catalog
        from being spuriously blocked while the taxonomy_state table is still
        empty after migration.

        Also backfills applied_categories when a v2->v3 upgrade left the hash
        present but the category set NULL (the only case where the two diverge).
        """
        if self._schema_only:
            return
        current_categories = self.current_taxonomy_categories()
        if self.get_applied_taxonomy_hash() is None:
            self.set_applied_taxonomy_hash(self.current_taxonomy_hash(), current_categories)
            return
        if self.get_applied_taxonomy_categories() is None:
            applied_hash = self.get_applied_taxonomy_hash()
            # Only backfill categories when the hash matches the current taxonomy.
            # If they differ, the applied hash predates the current taxonomy and we
            # cannot know its category set; leave categories NULL so the recategory
            # diff falls back to DB contents for this one-off transition.
            if applied_hash is not None and applied_hash == self.current_taxonomy_hash():
                self.set_applied_taxonomy_hash(applied_hash, current_categories)

    def taxonomy_needs_recategory(self) -> bool:
        """True when the current categories.yaml differs from the last applied hash."""
        return self.current_taxonomy_hash() != self.get_applied_taxonomy_hash()

    def search_catalog_projection(
        self, terms: list[str], *, limit: int = 5, kb_ids: list[str] | None = None
    ) -> list[dict]:
        """Search only public catalog fields; never inspect document Markdown."""
        if kb_ids is not None and not kb_ids:
            return []
        source_join = ""
        organization_en = organization_zh = "f.source_site"
        source_search_fields = ["f.source_site"]
        if not self._schema_only:
            source_join = f"LEFT JOIN canonical_sources s ON s.source_key = {source_sql()}"
            organization_en = "COALESCE(s.name_en, 'Source pending confirmation')"
            organization_zh = "COALESCE(s.name_zh, '来源待确认')"
            source_search_fields = ["s.source_key", organization_en, organization_zh]
        bilingual = [
            (
                f"json_extract(c.bilingual_metadata_json, '$.{lang}.{field}')"
                if self._schema_only
                else f"NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{{{lang},{field}}}'"
            )
            for lang in ("en", "zh")
            for field in ("title", "summary")
        ]
        fields = [
            "f.title",
            "f.original_filename",
            "c.summary",
            "c.category",
            *source_search_fields,
            *bilingual,
        ]
        searchable = " || ' ' || ".join(f"COALESCE({field}, '')" for field in fields)
        conditions = " OR ".join(f"LOWER({searchable}) LIKE ? ESCAPE '\\'" for _ in terms) or "1=1"
        params = [
            "%" + term.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for term in terms
        ]
        membership = (
            "AND EXISTS (SELECT 1 FROM rag_kb_files k WHERE k.file_url = f.url "
            f"AND k.kb_id IN ({', '.join('?' for _ in kb_ids)}))"
            if kb_ids is not None
            else ""
        )
        order_by = "f.last_seen DESC, f.url"
        rank_params = []
        if kb_ids is not None and terms:
            rank_fields = (("f.title", 6), (organization_en, 2), ("c.summary", 1))
            rank_parts = [
                f"CASE WHEN LOWER(COALESCE({field}, '')) LIKE ? ESCAPE '\\' "
                f"THEN {weight} ELSE 0 END"
                for _ in terms
                for field, weight in rank_fields
            ]
            order_by = f"({' + '.join(rank_parts)}) DESC, {order_by}"
            rank_params = [pattern for pattern in params for _ in rank_fields]
        rows = self._conn.execute(
            f"""SELECT f.url, f.title, f.original_filename, {organization_en}, f.published_time,
                       c.category, c.summary, c.bilingual_metadata_json, c.catalog_version,
                       c.updated_at, {organization_zh}, f.first_seen
                FROM files f LEFT JOIN catalog_items c ON c.file_url = f.url
                {source_join}
                WHERE f.deleted_at IS NULL AND f.local_path IS NOT NULL AND f.local_path != ''
                  AND ({conditions}) {membership}
                ORDER BY {order_by} LIMIT ?""",
            (*params, *(kb_ids or []), *rank_params, min(50, max(1, limit))),
        ).fetchall()
        return [
            dict(
                zip(
                    (
                        "file_url",
                        "title",
                        "filename",
                        "organization",
                        "date",
                        "category",
                        "summary",
                        "bilingual_metadata",
                        "version",
                        "updated_at",
                        "organization_zh",
                        "first_seen",
                    ),
                    row,
                )
            )
            for row in rows
        ]

    def query_files_with_catalog(
        self,
        *,
        limit: int | None = 20,
        offset: int = 0,
        order_by: str | None = None,
        order_dir: str = "desc",
        query: str = "",
        search_markdown_content: bool = True,
        source: str = "",
        exclude_source: str = "",
        exclude_sources: Iterable[str] = (),
        category: str = "",
        include_deleted: bool = False,
        first_seen_from: str | None = None,
        first_seen_before: str | None = None,
        published_time_from: str | None = None,
        published_time_before: str | None = None,
        snapshot_id: str = "",
        exclude_urls: Iterable[str] = (),
        only_urls: list[str] | None = None,
        material_view: bool = False,
        allow_material_markdown: bool = True,
        include_publication_date: bool = False,
        version_first_seen: bool = False,
    ) -> tuple[list[dict], int]:
        """Query files with catalog information, filtering and pagination.

        Args:
            limit: Maximum number of results
            offset: Offset for pagination
            order_by: Column to order by
            order_dir: Order direction ('asc' or 'desc')
            query: Search term for file and catalog fields
            search_markdown_content: Whether the query may match extracted Markdown body text
            source: Source site filter
            exclude_source: Canonical source to omit
            exclude_sources: Additional canonical sources to omit
            category: Category filter
            include_deleted: Whether to include deleted files
            first_seen_from: Inclusive first-seen RFC3339 boundary
            first_seen_before: Exclusive first-seen RFC3339 boundary
            published_time_from: Inclusive UTC-date boundary for verified day-precision publication
            published_time_before: Exclusive UTC-date boundary for verified day-precision publication
            snapshot_id: Restrict rows to immutable weekly snapshot membership
            only_urls: Restrict rows to these exact URLs
            version_first_seen: Use the current exact version's intake timestamp for original rows

        Returns:
            Tuple of (list of file dicts, total count)
        """
        snapshot_id = str(snapshot_id or "").strip()
        material_view = bool(
            material_view and not snapshot_id and not include_deleted and not self._schema_only
        )
        if order_by is None:
            order_by = "publication_date" if material_view else "last_seen"
        if order_by not in self._QUERY_ORDER_COLUMN_MAP:
            if order_by != "snapshot_order" or not snapshot_id:
                order_by = "last_seen"
        order_column = (
            "m.ordinal" if order_by == "snapshot_order" else self._QUERY_ORDER_COLUMN_MAP[order_by]
        )
        if order_by == "source_site" and not self._schema_only:
            order_column = (
                f"(SELECT s.name_en FROM canonical_sources s WHERE s.source_key = {source_sql()})"
            )

        # Validate order_dir to prevent SQL injection
        if order_dir.lower() not in ["asc", "desc"]:
            order_dir = "desc"

        # Build query
        filters = []

        # When not including deleted files, only show files with valid local_path
        # When including deleted files, show all (deleted files have local_path cleared)
        params = []
        from_clause = "files f"
        snapshot_original_filename = "f.original_filename"
        snapshot_first_seen = "f.first_seen"
        snapshot_url = "f.url"
        if snapshot_id:
            from_clause = "weekly_snapshot_members m LEFT JOIN files f ON f.url = m.file_url"
            snapshot_original_filename = "m.original_filename"
            snapshot_first_seen = "m.first_seen"
            snapshot_url = "m.file_url"
            filters.append("m.snapshot_id = ?")
            params.append(snapshot_id)
            if order_by == "first_seen":
                order_column = snapshot_first_seen

        exclusion, excluded = _exclude_urls(exclude_urls, snapshot_url)
        if exclusion:
            filters.append(exclusion)
            params.extend(excluded)
        if only_urls is not None:
            filters.append(f"{snapshot_url} = ANY(?)")
            params.append(only_urls)

        if not include_deleted:
            if snapshot_id:
                filters.append(
                    "(f.url IS NULL OR (f.local_path IS NOT NULL AND f.local_path != '' "
                    "AND f.deleted_at IS NULL))"
                )
            else:
                filters.append("f.local_path IS NOT NULL AND f.local_path != ''")
                filters.append("f.deleted_at IS NULL")

        # Join with catalog_items when query/category filters need catalog fields,
        # and later for result projection even without filters.
        catalog_join_clause = f"LEFT JOIN catalog_items c ON c.file_url = {snapshot_url}"
        join_clause = ""

        if query:
            join_clause = catalog_join_clause
            markdown_search = (
                "OR LOWER(COALESCE(c.markdown_content, '')) LIKE ? "
                if search_markdown_content
                else ""
            )
            bilingual_search = (
                "OR LOWER(COALESCE(json_extract(c.bilingual_metadata_json, '$.zh.title'), '')) LIKE ? "
                "OR LOWER(COALESCE(json_extract(c.bilingual_metadata_json, '$.zh.summary'), '')) LIKE ? "
                "OR LOWER(COALESCE(json_extract(c.bilingual_metadata_json, '$.zh.keywords'), '')) LIKE ? "
                "OR LOWER(COALESCE(json_extract(c.bilingual_metadata_json, '$.en.title'), '')) LIKE ? "
                "OR LOWER(COALESCE(json_extract(c.bilingual_metadata_json, '$.en.summary'), '')) LIKE ? "
                "OR LOWER(COALESCE(json_extract(c.bilingual_metadata_json, '$.en.keywords'), '')) LIKE ?"
                if self._schema_only
                else "OR LOWER(COALESCE(NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{zh,title}', '')) LIKE ? "
                "OR LOWER(COALESCE(NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{zh,summary}', '')) LIKE ? "
                "OR LOWER(COALESCE(NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{zh,keywords}', '')) LIKE ? "
                "OR LOWER(COALESCE(NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{en,title}', '')) LIKE ? "
                "OR LOWER(COALESCE(NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{en,summary}', '')) LIKE ? "
                "OR LOWER(COALESCE(NULLIF(c.bilingual_metadata_json, '')::jsonb #>> '{en,keywords}', '')) LIKE ?"
            )
            filters.append(
                "(LOWER(COALESCE(f.title, '')) LIKE ? "
                f"OR LOWER(COALESCE({snapshot_original_filename}, '')) LIKE ? "
                f"OR LOWER(COALESCE({snapshot_url}, '')) LIKE ? "
                "OR LOWER(COALESCE(c.summary, '')) LIKE ? "
                "OR LOWER(COALESCE(c.keywords, '')) LIKE ? "
                "OR LOWER(COALESCE(c.category, '')) LIKE ? "
                f"{markdown_search}"
                f"{bilingual_search})"
            )
            search_term = f"%{query.lower()}%"
            params.extend([search_term] * (12 + int(search_markdown_content)))

        if source:
            if self._schema_only:
                filters.append("lower(trim(f.source_site)) = ?")
                params.append(source.strip().lower())
            else:
                key, _ = resolve_bookmark(self._conn, source)
                filters.append(f"{source_sql()} = ?")
                params.append(key or "__unresolved_bookmark__")
        source_exclusion, excluded_keys = self._excluded_source_filter(
            (exclude_source, *exclude_sources)
        )
        if source_exclusion:
            filters.append(source_exclusion)
            params.extend(excluded_keys)

        if category:
            join_clause = catalog_join_clause
            if category == "__uncategorized__":
                filters.append(
                    "("
                    "c.file_url IS NULL "
                    "OR TRIM(COALESCE(c.category, '')) = '' "
                    "OR TRIM(COALESCE(c.summary, '')) = '' "
                    "OR (TRIM(COALESCE(c.category, '')) != '' AND TRIM(COALESCE(c.category, '')) LIKE '(%)')"
                    ")"
                )
            else:
                # Precise matching for semicolon-separated categories
                # Category format: "AI; Risk & Capital; Pricing"
                # Match exact string, OR start of list, OR end of list, OR middle of list
                filters.append(
                    "(c.category = ? OR c.category LIKE ? OR c.category LIKE ? OR c.category LIKE ?)"
                )
                params.extend([category, f"{category};%", f"%; {category}", f"%; {category};%"])

        intake_metadata = "c.bilingual_metadata_json"
        if version_first_seen and not (snapshot_id or material_view or self._schema_only):
            from ai_actuarial.report_material_site import (
                MEMBER_BINDINGS,
                VERSION_INTAKE_METADATA,
                VERSION_INTAKE_TIME,
            )

            snapshot_first_seen = VERSION_INTAKE_TIME
            intake_metadata = VERSION_INTAKE_METADATA
            join_clause = catalog_join_clause + MEMBER_BINDINGS
            if order_by == "first_seen":
                order_column = snapshot_first_seen

        window_filters, window_params = _timestamp_filters(
            snapshot_first_seen, first_seen_from, first_seen_before
        )
        filters.extend(window_filters)
        params.extend(window_params)
        publication_window = published_time_from is not None or published_time_before is not None
        publication_order = order_by == "publication_date"
        publication_query = publication_order or publication_window
        introduction_urls = set()
        if material_view:
            from ai_actuarial.report_material_site import (
                BOUND_MATERIAL_VERSION_HISTORY,
                INTRODUCTION_MARKDOWN,
                MATERIAL_KEY,
                MATERIAL_SORT_TIME,
                MEMBER_BINDINGS,
                SUPPLEMENT_BINDING,
                VISIBLE,
                site_report_member_readable,
            )

        # Get total count
        count_value = "COUNT(*)"
        if material_view:
            join_clause = catalog_join_clause + MEMBER_BINDINGS + SUPPLEMENT_BINDING
            count_value = f"COUNT(DISTINCT {MATERIAL_KEY})"
            members = self._conn.execute(
                f"SELECT f.url, f.local_path, f.sha256, {INTRODUCTION_MARKDOWN}, rm.role "
                f"FROM files f {join_clause} "
                f"WHERE {VISIBLE} AND EXISTS (SELECT 1 FROM report_material_members expected "
                "WHERE expected.url = f.url AND expected.sha256 = f.sha256) "
                "ORDER BY f.url",
                (allow_material_markdown,),
            ).fetchall()
            unreadable = []
            for url, path, sha, markdown, role in members:
                if not site_report_member_readable(
                    self, path, sha, markdown, reuse_raw_checksum=True
                ):
                    unreadable.append(url)
                elif role == "introduction":
                    introduction_urls.add(url)
            if unreadable:
                filters.append("NOT (f.url = ANY(?))")
                params.append(unreadable)
        where_clause = " AND ".join(filters) if filters else "1=1"
        total = 0
        if not publication_query:
            count_query = f"""
                SELECT {count_value}
                FROM {from_clause}
                {join_clause}
                WHERE {where_clause}
            """
            total = self._conn.execute(count_query, tuple(params)).fetchone()[0]

        # Get files with catalog data using validated column mapping
        # Always use LEFT JOIN to return category columns even if not filtering
        if not join_clause:
            join_clause = catalog_join_clause

        direction = order_dir.upper()
        order_clause = f"{order_column} {direction}, {snapshot_url}"
        if publication_order:
            order_clause = snapshot_url
        pagination = "" if publication_query else "LIMIT ? OFFSET ?"
        select_fields = f"""
                   {snapshot_url}, f.sha256, f.title, f.source_site, f.source_page_url,
                   {snapshot_original_filename}, f.local_path, f.bytes, f.content_type,
                   f.last_modified, f.etag, f.published_time, {snapshot_first_seen},
                   f.last_seen, f.crawl_time, f.deleted_at,
                   c.category, c.summary, c.keywords,
                   CASE
                       WHEN TRIM(COALESCE(c.markdown_source, '')) != ''
                         OR c.markdown_updated_at IS NOT NULL
                       THEN 1 ELSE 0
                   END AS has_markdown,
                   c.markdown_source, c.markdown_updated_at,
                   c.rag_chunk_count, c.rag_indexed_at,
                   {intake_metadata}
        """
        if material_view:
            group_order = f"r.sort_value {direction} NULLS LAST, r.material_key"
            if order_by == "first_seen":
                group_order = (
                    f"ai_julianday(r.material_first_seen) {direction} NULLS LAST, r.material_key"
                )
            elif publication_order:
                group_order = "r.material_key"
            query_sql = f"""
                WITH intake_history AS (
                    SELECT {MATERIAL_KEY} AS material_key, {MATERIAL_SORT_TIME} AS first_seen
                    FROM files f {join_clause}
                    WHERE {VISIBLE}
                    UNION ALL
                    SELECT 'hub:' || m.material_id::text, v.first_seen
                    {BOUND_MATERIAL_VERSION_HISTORY}
                ), earliest AS (
                    SELECT DISTINCT ON (material_key) material_key, first_seen
                    FROM intake_history
                    ORDER BY material_key, ai_julianday(first_seen) ASC NULLS LAST, first_seen
                ), ranked AS (
                    SELECT {select_fields}, {MATERIAL_KEY} AS material_key,
                           e.first_seen AS material_first_seen, {order_column} AS sort_value,
                           ROW_NUMBER() OVER (
                               PARTITION BY {MATERIAL_KEY}
                               ORDER BY CASE rm.role WHEN 'body' THEN 0
                                             WHEN 'introduction' THEN 1 ELSE 2 END,
                                        f.url
                           ) AS choice
                    FROM {from_clause} {join_clause}
                    LEFT JOIN earliest e ON e.material_key = {MATERIAL_KEY}
                    WHERE {where_clause}
                )
                SELECT * FROM ranked r WHERE r.choice = 1
                ORDER BY {group_order}
                {pagination}
            """
        else:
            query_sql = f"""
                SELECT {select_fields}
                FROM {from_clause}
                {join_clause}
                WHERE {where_clause}
                ORDER BY {order_clause}
                {pagination}
            """
        if pagination:
            params.extend([limit, offset])
        cur = self._conn.execute(query_sql, tuple(params))

        files = []
        for row in cur.fetchall():
            file_dict = {
                "url": row[0],
                "sha256": row[1],
                "title": row[2],
                "source_site": row[3],
                "source_page_url": row[4],
                "original_filename": row[5],
                "local_path": row[6],
                "bytes": row[7],
                "content_type": row[8],
                "last_modified": row[9],
                "etag": row[10],
                "published_time": row[11],
                "first_seen": row[12],
                "last_seen": row[13],
                "crawl_time": row[14],
                "deleted_at": row[15],
                "category": row[16],
                "summary": row[17],
                "keywords": row[18],
                "has_markdown": bool(row[19]),
                "markdown_source": row[20],
                "markdown_updated_at": row[21],
                "rag_chunk_count": row[22] or 0,
                "rag_indexed_at": row[23],
                "bilingual_metadata": self._decode_bilingual_metadata(row[24]),
            }
            if material_view:
                file_dict["material_key"] = row[25]
                file_dict["material_first_seen"] = row[26]
            files.append(file_dict)

        if publication_query or material_view or include_publication_date:
            from .publication_date_site import publication_references, site_file_date_projection
            from .publication_dates import reviewed_catalog_publication_date

            date_urls = set()
            references = {}
            if files and not self._schema_only and self._conn.table_exists("original_date_events"):
                date_urls = {
                    url
                    for (url,) in self._conn.execute(
                        "SELECT DISTINCT url FROM original_date_events WHERE url = ANY(?)",
                        (list({row["url"] for row in files}),),
                    ).fetchall()
                } | introduction_urls
                if date_urls and not snapshot_id:
                    references = publication_references(self, date_urls)
            for row in files:
                dates = (
                    site_file_date_projection(self, row, material=material_view)
                    if row["url"] in date_urls
                    else None
                )
                publication = dates["publication"] if dates else {}
                row["publication_date"] = (
                    publication.get("value") if publication.get("status") == "verified" else None
                )
                if dates:
                    row["date_evidence"] = dates
                    if material_view:
                        row["published_time"] = row["publication_date"]
                elif (
                    publication_query
                    and not snapshot_id
                    and row["local_path"]
                    and not row["deleted_at"]
                ):
                    row["publication_date"] = reviewed_catalog_publication_date(row)
                if not row["publication_date"] and row["local_path"] and not row["deleted_at"]:
                    reference = references.get((row["url"], row["sha256"]))
                    if reference:
                        row["publication_reference"] = reference

        if publication_window:
            start = self._parse_iso_to_utc(published_time_from)
            end = self._parse_iso_to_utc(published_time_before)
            files = [
                row
                for row in files
                if (value := row["publication_date"])
                and len(value) == 10
                and (start is None or start.date().isoformat() <= value)
                and (end is None or value < end.date().isoformat())
            ]
        if publication_order:

            def display_date(row):
                return row["publication_date"] or row.get("publication_reference", {}).get(
                    "value", ""
                )

            dated = [row for row in files if display_date(row)]
            # ISO year, year-month and day strings compare in calendar order without padding.
            dated.sort(key=display_date, reverse=direction == "DESC")
            files = dated + [row for row in files if not display_date(row)]
        if publication_query:
            total = len(files)
            files = files[offset : offset + limit if limit is not None else None]

        for row in files:
            row["keywords"] = self._decode_public_keywords(row["keywords"])
        return [self._project_source(row) for row in files], total

    @staticmethod
    def _decode_public_keywords(raw: object) -> list[str]:
        """Return usable public keyword strings without trusting stored JSON shape."""
        if isinstance(raw, (list, tuple)):
            values = raw
        else:
            text = str(raw or "").strip()
            if not text:
                return []
            try:
                decoded = json.loads(text)
            except (TypeError, ValueError):
                values = text.split(",")
            else:
                if not isinstance(decoded, list):
                    return []
                values = decoded
        return [value.strip() for value in values if isinstance(value, str) and value.strip()]

    @staticmethod
    def _decode_bilingual_metadata(raw: object) -> dict[str, Any]:
        from .bilingual_metadata import parse_bilingual_metadata

        return parse_bilingual_metadata(raw)

    def count_files_first_seen_between(
        self,
        *,
        period_start: str,
        period_end: str,
    ) -> int:
        """Count non-deleted files first discovered in [period_start, period_end)."""
        row = self._conn.execute(
            """
            SELECT COUNT(*)
            FROM files
            WHERE deleted_at IS NULL
              AND first_seen IS NOT NULL
              AND ai_julianday(first_seen) >= ai_julianday(?)
              AND ai_julianday(first_seen) < ai_julianday(?)
            """,
            (period_start, period_end),
        ).fetchone()
        return int(row[0] if row else 0)

    def list_file_identities_first_seen_between(
        self,
        *,
        period_start: str,
        period_end: str,
    ) -> list[dict[str, Any]]:
        """Return stable weekly member identities without preview limiting."""
        cur = self._conn.execute(
            """
            SELECT url, first_seen, original_filename, sha256
            FROM files
            WHERE deleted_at IS NULL
              AND first_seen IS NOT NULL
              AND ai_julianday(first_seen) >= ai_julianday(?)
              AND ai_julianday(first_seen) < ai_julianday(?)
            ORDER BY first_seen DESC, url ASC
            """,
            (period_start, period_end),
        )
        return [
            {
                "url": str(row[0]),
                "first_seen": str(row[1]),
                "original_filename": row[2],
                "sha256": row[3],
            }
            for row in cur.fetchall()
        ]

    def list_files_first_seen_between(
        self,
        *,
        period_start: str,
        period_end: str,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return non-deleted files first discovered in [period_start, period_end)."""
        safe_limit = max(1, min(int(limit or 500), 5000))
        cur = self._conn.execute(
            """
            SELECT
                f.url, f.title, f.source_site, f.source_page_url, f.original_filename,
                f.bytes, f.content_type, f.published_time, f.first_seen, f.last_seen,
                ci.summary, ci.category, ci.keywords
            FROM files f
            LEFT JOIN catalog_items ci ON ci.file_url = f.url
            WHERE f.deleted_at IS NULL
              AND f.first_seen IS NOT NULL
              AND ai_julianday(f.first_seen) >= ai_julianday(?)
              AND ai_julianday(f.first_seen) < ai_julianday(?)
            ORDER BY f.first_seen DESC, f.url ASC
            LIMIT ?
            """,
            (period_start, period_end, safe_limit),
        )
        rows = cur.fetchall()
        columns = [desc[0] for desc in cur.description]
        files = []
        for row in rows:
            item = dict(zip(columns, row))
            raw_keywords = item.get("keywords")
            if isinstance(raw_keywords, str) and raw_keywords.strip():
                try:
                    item["keywords"] = json.loads(raw_keywords)
                except json.JSONDecodeError:
                    item["keywords"] = [raw_keywords]
            elif raw_keywords in (None, ""):
                item["keywords"] = []
            files.append(item)
        return files

    @staticmethod
    def _decode_weekly_snapshot_row(
        row: sqlite3.Row | tuple[Any, ...] | None,
        *,
        include_detail: bool = False,
    ) -> dict[str, Any] | None:
        if row is None:
            return None
        keys = [
            "id",
            "period_start",
            "period_end",
            "generated_at",
            "status",
            "file_count",
            "summary_markdown",
            "metadata_json",
        ]
        data = dict(zip(keys, row))
        try:
            metadata = json.loads(str(data.pop("metadata_json") or "{}"))
        except json.JSONDecodeError:
            metadata = {}
        data["metadata"] = metadata if isinstance(metadata, dict) else {}
        if not include_detail:
            data.pop("summary_markdown", None)
        return data

    def get_weekly_snapshot(
        self,
        *,
        snapshot_id: str,
        include_detail: bool = False,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT id, period_start, period_end, generated_at, status, file_count,
                   summary_markdown, metadata_json
            FROM weekly_snapshots
            WHERE id = ?
            LIMIT 1
            """,
            (snapshot_id,),
        ).fetchone()
        return self._decode_weekly_snapshot_row(row, include_detail=include_detail)

    def get_published_weekly_snapshot_for_period(
        self,
        *,
        period_start: str,
        period_end: str,
        include_detail: bool = False,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT id, period_start, period_end, generated_at, status, file_count,
                   summary_markdown, metadata_json
            FROM weekly_snapshots
            WHERE period_start = ? AND period_end = ? AND status = 'published'
            LIMIT 1
            """,
            (period_start, period_end),
        ).fetchone()
        return self._decode_weekly_snapshot_row(row, include_detail=include_detail)

    def publish_weekly_snapshot(
        self,
        summary: dict[str, Any],
        *,
        members: list[dict[str, Any]],
        force: bool = False,
        request_started_at: str | None = None,
    ) -> dict[str, Any]:
        """Atomically publish one weekly snapshot while preserving prior success."""
        period_start = str(summary.get("period_start") or "").strip()
        period_end = str(summary.get("period_end") or "").strip()
        if not period_start or not period_end:
            raise ValueError("period_start and period_end are required")

        with self.transaction(immediate=True):
            self._conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                (f"weekly-snapshot:{period_start}:{period_end}",),
            )
            existing = self.get_published_weekly_snapshot_for_period(
                period_start=period_start,
                period_end=period_end,
                include_detail=True,
            )
            if existing is not None and not force:
                return existing
            if existing is not None and force and request_started_at:
                try:
                    existing_at = datetime.fromisoformat(str(existing["generated_at"]))
                    requested_at = datetime.fromisoformat(request_started_at)
                except ValueError:
                    pass
                else:
                    if existing_at > requested_at:
                        return existing

            provisional_generated_at = request_started_at or datetime.now(timezone.utc).isoformat()
            snapshot_id = str(summary.get("id") or f"weekly-{uuid.uuid4().hex}")
            file_count = int(summary.get("file_count", len(members)) or 0)
            metadata = dict(summary.get("metadata") or {})
            if existing is not None:
                self._conn.execute(
                    "UPDATE weekly_snapshots SET status = 'superseded' WHERE id = ?",
                    (existing["id"],),
                )
            self._conn.execute(
                """
                INSERT INTO weekly_snapshots (
                    id, period_start, period_end, generated_at, status, file_count,
                    summary_markdown, metadata_json
                ) VALUES (?, ?, ?, ?, 'published', ?, ?, ?)
                """,
                (
                    snapshot_id,
                    period_start,
                    period_end,
                    provisional_generated_at,
                    file_count,
                    str(summary.get("summary_markdown") or ""),
                    json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                ),
            )
            self._conn.executemany(
                """
                INSERT INTO weekly_snapshot_members (
                    snapshot_id, file_url, first_seen, original_filename, ordinal
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    (
                        snapshot_id,
                        str(member.get("url") or ""),
                        str(member.get("first_seen") or ""),
                        member.get("original_filename"),
                        ordinal,
                    )
                    for ordinal, member in enumerate(members)
                ),
            )
            generated_at = self.now()
            self._conn.execute(
                "UPDATE weekly_snapshots SET generated_at = ? WHERE id = ?",
                (generated_at, snapshot_id),
            )

        return self.get_weekly_snapshot(snapshot_id=snapshot_id, include_detail=True) or {}

    def list_weekly_snapshots(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        safe_limit = max(1, min(int(limit or 20), 100))
        safe_offset = max(0, int(offset or 0))
        total_row = self._conn.execute(
            "SELECT COUNT(*) FROM weekly_snapshots WHERE status = 'published'"
        ).fetchone()
        total = int(total_row[0] if total_row else 0)
        cur = self._conn.execute(
            """
            SELECT id, period_start, period_end, generated_at, status, file_count,
                   summary_markdown, metadata_json
            FROM weekly_snapshots
            WHERE status = 'published'
            ORDER BY period_end DESC, generated_at DESC
            LIMIT ? OFFSET ?
            """,
            (safe_limit, safe_offset),
        )
        return [
            self._decode_weekly_snapshot_row(row, include_detail=False) or {}
            for row in cur.fetchall()
        ], total

    def get_latest_weekly_snapshot(
        self,
        *,
        now: str,
        include_detail: bool = False,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT id, period_start, period_end, generated_at, status, file_count,
                   summary_markdown, metadata_json
            FROM weekly_snapshots
            WHERE status = 'published' AND period_end <= ?
            ORDER BY period_end DESC, generated_at DESC
            LIMIT 1
            """,
            (now,),
        ).fetchone()
        return self._decode_weekly_snapshot_row(row, include_detail=include_detail)

    def list_weekly_snapshot_files(
        self,
        *,
        snapshot_id: str,
        limit: int = 100,
        offset: int = 0,
        include_publication: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        snapshot = self.get_weekly_snapshot(snapshot_id=snapshot_id)
        if snapshot is None:
            raise KeyError(snapshot_id)
        safe_limit = max(1, min(int(limit or 100), 500))
        safe_offset = max(0, int(offset or 0))
        publication_column = (
            ", f.published_time, (f.url IS NOT NULL AND f.deleted_at IS NULL), "
            "f.source_site, f.source_page_url"
            if include_publication
            else ""
        )
        cur = self._conn.execute(
            f"""
            SELECT
                m.file_url,
                COALESCE(NULLIF(TRIM(f.title), ''),
                         NULLIF(TRIM(m.original_filename), ''), '') AS title,
                m.original_filename,
                m.first_seen,
                ci.category,
                ci.keywords,
                ci.summary,
                ci.bilingual_metadata_json{publication_column}
            FROM weekly_snapshot_members m
            LEFT JOIN files f ON f.url = m.file_url
            LEFT JOIN catalog_items ci ON ci.file_url = m.file_url
            WHERE m.snapshot_id = ?
            ORDER BY m.ordinal
            LIMIT ? OFFSET ?
            """,
            (snapshot_id, safe_limit, safe_offset),
        )
        files = [
            {
                "url": str(row[0]),
                "title": str(row[1]),
                "original_filename": row[2],
                "first_seen": str(row[3]),
                "category": row[4],
                "keywords": self._decode_public_keywords(row[5]),
                "summary": row[6],
                "bilingual_metadata": self._decode_bilingual_metadata(row[7]),
                **(
                    {
                        "published_time": row[8],
                        "file_available": row[9],
                        "source_site": row[10],
                        "source_page_url": row[11],
                    }
                    if include_publication
                    else {}
                ),
            }
            for row in cur.fetchall()
        ]
        return files, int(snapshot["file_count"])

    @staticmethod
    def _decode_weekly_explanation_row(
        row: sqlite3.Row | tuple[Any, ...] | None,
    ) -> dict[str, Any] | None:
        if row is None:
            return None
        keys = [
            "snapshot_id",
            "input_fingerprint",
            "explanation_zh",
            "explanation_en",
            "provider",
            "model",
            "prompt_version",
            "generated_at",
            "status",
            "error",
            "coverage_json",
            "claim_fingerprint",
            "claim_token",
            "claim_expires_at",
        ]
        data = dict(zip(keys, row))
        try:
            coverage = json.loads(str(data.pop("coverage_json") or "{}"))
        except json.JSONDecodeError:
            coverage = {}
        data["coverage"] = coverage if isinstance(coverage, dict) else {}
        return data

    def get_weekly_explanation(self, *, snapshot_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT snapshot_id, input_fingerprint, explanation_zh, explanation_en,
                   provider, model, prompt_version, generated_at, status, error,
                   coverage_json, claim_fingerprint, claim_token, claim_expires_at
            FROM weekly_explanations
            WHERE snapshot_id = ?
            LIMIT 1
            """,
            (snapshot_id,),
        ).fetchone()
        return self._decode_weekly_explanation_row(row)

    def claim_weekly_explanation(
        self,
        explanation: Mapping[str, Any],
        *,
        lease_ttl_seconds: float,
        force: bool = False,
    ) -> dict[str, Any]:
        snapshot_id = str(explanation.get("snapshot_id") or "").strip()
        input_fingerprint = str(explanation.get("input_fingerprint") or "").strip()
        prompt_version = str(explanation.get("prompt_version") or "").strip()
        if not snapshot_id or not input_fingerprint or not prompt_version:
            raise ValueError("snapshot_id, input_fingerprint, and prompt_version are required")
        lease_ttl = max(0.1, float(lease_ttl_seconds))
        now = datetime.now(timezone.utc)
        claim_expires_at = (now + timedelta(seconds=lease_ttl)).isoformat(timespec="microseconds")
        now_text = now.isoformat(timespec="microseconds")
        generated_at = str(explanation.get("generated_at") or now_text)
        coverage = dict(explanation.get("coverage") or {})
        claim_token = uuid.uuid4().hex
        state = "busy"
        with self.transaction(immediate=True):
            existing = self.get_weekly_explanation(snapshot_id=snapshot_id)
            if (
                not force
                and existing is not None
                and existing.get("status") == "complete"
                and existing.get("input_fingerprint") == input_fingerprint
            ):
                return {
                    "state": "complete",
                    "claim_token": "",
                    "explanation": existing,
                }
            if existing is None:
                inserted = self._conn.execute(
                    """
                    INSERT INTO weekly_explanations (
                        snapshot_id, input_fingerprint, explanation_zh, explanation_en,
                        provider, model, prompt_version, generated_at, status, error,
                        coverage_json, claim_fingerprint, claim_token, claim_expires_at
                    ) VALUES (?, ?, '', '', ?, ?, ?, ?, 'failed', '', ?, ?, ?, ?)
                    ON CONFLICT(snapshot_id) DO NOTHING
                    """,
                    (
                        snapshot_id,
                        input_fingerprint,
                        str(explanation.get("provider") or ""),
                        str(explanation.get("model") or ""),
                        prompt_version,
                        generated_at,
                        json.dumps(coverage, ensure_ascii=False, sort_keys=True),
                        input_fingerprint,
                        claim_token,
                        claim_expires_at,
                    ),
                )
                state = "claimed" if inserted.rowcount == 1 else "busy"
            else:
                updated = self._conn.execute(
                    """
                    UPDATE weekly_explanations
                    SET claim_fingerprint = ?, claim_token = ?, claim_expires_at = ?
                    WHERE snapshot_id = ?
                      AND (? OR NOT (status = 'complete' AND input_fingerprint = ?))
                      AND (
                          claim_token = '' OR claim_expires_at = ''
                          OR ai_julianday(claim_expires_at) <= ai_julianday(?)
                      )
                    """,
                    (
                        input_fingerprint,
                        claim_token,
                        claim_expires_at,
                        snapshot_id,
                        force,
                        input_fingerprint,
                        now_text,
                    ),
                )
                if updated.rowcount == 1:
                    state = "claimed"
        current = self.get_weekly_explanation(snapshot_id=snapshot_id)
        if (
            not force
            and state != "claimed"
            and current is not None
            and current.get("status") == "complete"
            and current.get("input_fingerprint") == input_fingerprint
        ):
            state = "complete"
            claim_token = ""
            return {"state": state, "claim_token": claim_token, "explanation": current}
        return {
            "state": state,
            "claim_token": claim_token if state == "claimed" else "",
            "explanation": current,
        }

    def finalize_weekly_explanation(
        self,
        explanation: Mapping[str, Any],
        *,
        claim_token: str,
    ) -> dict[str, Any]:
        snapshot_id = str(explanation.get("snapshot_id") or "").strip()
        input_fingerprint = str(explanation.get("input_fingerprint") or "").strip()
        prompt_version = str(explanation.get("prompt_version") or "").strip()
        normalized_claim_token = str(claim_token or "").strip()
        status = str(explanation.get("status") or "").strip()
        if (
            not snapshot_id
            or not input_fingerprint
            or not prompt_version
            or not normalized_claim_token
        ):
            raise ValueError(
                "snapshot_id, input_fingerprint, prompt_version, and claim_token are required"
            )
        if status not in {"complete", "failed"}:
            raise ValueError("weekly explanation status must be complete or failed")
        generated_at = str(explanation.get("generated_at") or self.now())
        coverage = dict(explanation.get("coverage") or {})
        with self.transaction(immediate=True):
            existing = self.get_weekly_explanation(snapshot_id=snapshot_id)
            if (
                status == "failed"
                and existing
                and existing["status"] == "complete"
                and existing.get("claim_token") == normalized_claim_token
                and existing.get("claim_fingerprint") == input_fingerprint
            ):
                previous_coverage = dict(existing.get("coverage") or {})
                previous_coverage["last_failed_attempt"] = {
                    "input_fingerprint": input_fingerprint,
                    "error": str(explanation.get("error") or ""),
                    "generated_at": generated_at,
                    "coverage": coverage,
                }
                retained = self._conn.execute(
                    "UPDATE weekly_explanations SET coverage_json = ?, claim_fingerprint = '', "
                    "claim_token = '', claim_expires_at = '' WHERE snapshot_id = ? AND claim_token = ?",
                    (
                        json.dumps(previous_coverage, ensure_ascii=False, sort_keys=True),
                        snapshot_id,
                        normalized_claim_token,
                    ),
                )
                return {
                    "finalized": retained.rowcount == 1,
                    "explanation": self.get_weekly_explanation(snapshot_id=snapshot_id),
                }
            updated = self._conn.execute(
                """
                UPDATE weekly_explanations
                SET input_fingerprint = ?, explanation_zh = ?, explanation_en = ?,
                    provider = ?, model = ?, prompt_version = ?, generated_at = ?,
                    status = ?, error = ?, coverage_json = ?,
                    claim_fingerprint = '', claim_token = '', claim_expires_at = ''
                WHERE snapshot_id = ?
                  AND claim_fingerprint = ?
                  AND claim_token = ?
                """,
                (
                    input_fingerprint,
                    str(explanation.get("explanation_zh") or ""),
                    str(explanation.get("explanation_en") or ""),
                    str(explanation.get("provider") or ""),
                    str(explanation.get("model") or ""),
                    prompt_version,
                    generated_at,
                    status,
                    str(explanation.get("error") or ""),
                    json.dumps(coverage, ensure_ascii=False, sort_keys=True),
                    snapshot_id,
                    input_fingerprint,
                    normalized_claim_token,
                ),
            )
            finalized = updated.rowcount == 1
        return {
            "finalized": finalized,
            "explanation": self.get_weekly_explanation(snapshot_id=snapshot_id),
        }

    def _decode_weekly_update_summary_row(
        self, row: sqlite3.Row | tuple[Any, ...] | None
    ) -> dict[str, Any] | None:
        if row is None:
            return None
        keys = [
            "id",
            "period_start",
            "period_end",
            "generated_at",
            "file_count",
            "files_json",
            "summary_markdown",
            "metadata_json",
        ]
        data = dict(zip(keys, row))
        for json_field, output_field, default in (
            ("files_json", "files", []),
            ("metadata_json", "metadata", {}),
        ):
            try:
                data[output_field] = json.loads(data.pop(json_field) or json.dumps(default))
            except json.JSONDecodeError:
                data[output_field] = default
        return data

    def get_latest_weekly_update_summary(self) -> dict[str, Any] | None:
        snapshot = self.get_latest_weekly_snapshot(
            now=datetime.now(timezone.utc).isoformat(),
            include_detail=True,
        )
        if snapshot is not None:
            files, _total = self.list_weekly_snapshot_files(
                snapshot_id=str(snapshot["id"]),
                limit=500,
                offset=0,
            )
            snapshot["files"] = files
            return snapshot
        cur = self._conn.execute(
            """
            SELECT id, period_start, period_end, generated_at, file_count,
                   files_json, summary_markdown, metadata_json
            FROM weekly_update_summaries
            WHERE ai_julianday(period_end) <= ai_julianday(?)
            ORDER BY ai_julianday(period_end) DESC, ai_julianday(generated_at) DESC
            LIMIT 1
            """,
            (datetime.now(timezone.utc).isoformat(),),
        )
        return self._decode_weekly_update_summary_row(cur.fetchone())

    def list_weekly_update_summaries(
        self, *, limit: int = 20, offset: int = 0
    ) -> tuple[list[dict[str, Any]], int]:
        safe_limit = max(1, min(int(limit or 20), 100))
        safe_offset = max(0, int(offset or 0))
        legacy_not_published = """
            NOT EXISTS (
                SELECT 1
                FROM weekly_snapshots AS snapshot
                WHERE snapshot.status = 'published'
                  AND (
                      snapshot.id = legacy.id
                      OR (
                          ai_julianday(snapshot.period_start) = ai_julianday(legacy.period_start)
                          AND ai_julianday(snapshot.period_end) = ai_julianday(legacy.period_end)
                      )
                  )
            )
        """
        total = int(
            self._conn.execute(f"""
                SELECT COUNT(*)
                FROM (
                    SELECT id
                    FROM weekly_snapshots
                    WHERE status = 'published'
                    UNION ALL
                    SELECT legacy.id
                    FROM weekly_update_summaries AS legacy
                    WHERE {legacy_not_published}
                )
                """).fetchone()[0]
        )
        cur = self._conn.execute(
            f"""
            SELECT source, id, period_start, period_end, generated_at, file_count,
                   files_json, summary_markdown, metadata_json
            FROM (
                SELECT 'snapshot' AS source, id, period_start, period_end,
                       generated_at, file_count, NULL AS files_json,
                       summary_markdown, metadata_json
                FROM weekly_snapshots
                WHERE status = 'published'
                UNION ALL
                SELECT 'legacy' AS source, legacy.id, legacy.period_start,
                       legacy.period_end, legacy.generated_at, legacy.file_count,
                       legacy.files_json, legacy.summary_markdown, legacy.metadata_json
                FROM weekly_update_summaries AS legacy
                WHERE {legacy_not_published}
            )
            ORDER BY period_start DESC, generated_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (safe_limit, safe_offset),
        )
        summaries: list[dict[str, Any]] = []
        for row in cur.fetchall():
            source = str(row[0])
            summary = self._decode_weekly_update_summary_row(row[1:]) or {}
            if source == "snapshot":
                files, _total = self.list_weekly_snapshot_files(
                    snapshot_id=str(summary["id"]),
                    limit=500,
                    offset=0,
                )
                summary["files"] = files
            summaries.append(summary)
        return summaries, total

    def get_legacy_weekly_dates(self, snapshot_id: str) -> dict:
        if not self._conn.table_exists("weekly_legacy_member_dates"):
            return {}
        rows = self._conn.execute(
            "SELECT file_url, timing, published_time FROM weekly_legacy_member_dates WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchall()
        return {url: (timing, value) for url, timing, value in rows}

    def preserve_legacy_weekly_dates(self, url: str) -> None:
        if not self._schema_only and self._conn.table_exists("weekly_legacy_member_dates"):
            from ai_actuarial.api.services.weekly_updates import preserve_legacy_weekly_dates

            preserve_legacy_weekly_dates(self, url)

    def mark_file_deleted(self, url: str, deleted_time: str) -> None:
        """Mark a file and its catalog item as deleted.

        Args:
            url: File URL
            deleted_time: ISO timestamp for deletion
        """
        with self.transaction(immediate=True):
            self._lock_postgres_key("file", url)
            before = self._ready_data_builder_metadata_snapshot(url)
            self.preserve_legacy_weekly_dates(url)
            self._conn.execute(
                "UPDATE files SET deleted_at = ? WHERE url = ?",
                (deleted_time, url),
            )
            self._conn.execute(
                "UPDATE catalog_items SET status = 'deleted' WHERE file_url = ?",
                (url,),
            )
            self._mark_ready_data_builder_metadata_change(
                file_url=url,
                before=before,
                explicit_deletion=True,
            )

    def record_hub_file_version(
        self, url: str, version_id: int, sha256: str, previous: dict | None, *, received=True
    ) -> None:
        from ai_actuarial.report_material_site import record_site_version

        with self.transaction(immediate=True):
            self._lock_postgres_key("file", url)
            current = self.get_file_with_catalog(url)
            if not current or current["sha256"] != sha256:
                raise ValueError("site original changed before Hub version readback")
            # Only a new URL or a replacement of its original records an arrival.
            first_seen = None
            if received:
                if not previous:
                    first_seen = current["first_seen"]
                elif previous["sha256"] != sha256:
                    first_seen = current["last_seen"]
            record_site_version(self, current, version_id, first_seen=first_seen)

    def get_file_with_catalog(self, url: str, *, include_markdown: bool = True) -> dict | None:
        """Get file details with catalog information.

        Args:
            url: File URL

        Returns:
            Combined file and catalog dict or None if not found
        """
        markdown = (
            "c.markdown_content"
            if include_markdown
            else "COALESCE(c.markdown_content ~ '[^[:space:]]', FALSE)"
        )
        query = f"""
            SELECT f.url, f.sha256, f.title, f.source_site, f.source_page_url,
                   f.original_filename, f.local_path, f.bytes, f.content_type,
                   f.last_modified, f.etag, f.published_time, f.first_seen,
                   f.last_seen, f.crawl_time, f.deleted_at,
                   c.category, c.summary, c.keywords, c.status,
                   {markdown}, c.markdown_updated_at, c.markdown_source,
                   c.catalog_version, c.processed_at, c.updated_at,
                   c.rag_chunk_count, c.rag_indexed_at,
                   c.bilingual_metadata_json
            FROM files f
            LEFT JOIN catalog_items c ON c.file_url = f.url
            WHERE f.url = ?
        """
        cur = self._conn.execute(query, (url,))
        row = cur.fetchone()

        if not row:
            return None

        return self._project_source(
            {
                "url": row[0],
                "sha256": row[1],
                "title": row[2],
                "source_site": row[3],
                "source_page_url": row[4],
                "original_filename": row[5],
                "local_path": row[6],
                "bytes": row[7],
                "content_type": row[8],
                "last_modified": row[9],
                "etag": row[10],
                "published_time": row[11],
                "first_seen": row[12],
                "last_seen": row[13],
                "crawl_time": row[14],
                "deleted_at": row[15],
                "category": row[16],
                "summary": row[17],
                "keywords": json.loads(row[18]) if row[18] else [],
                "catalog_status": row[19],
                ("markdown_content" if include_markdown else "has_markdown"): row[20],
                "markdown_updated_at": row[21],
                "markdown_source": row[22],
                "catalog_version": row[23],
                "catalog_processed_at": row[24],
                "catalog_updated_at": row[25],
                "rag_chunk_count": row[26] or 0,
                "rag_indexed_at": row[27],
                "bilingual_metadata": self._decode_bilingual_metadata(row[28]),
            }
        )

    def update_file_metadata(
        self,
        url: str,
        *,
        title: str | None = None,
        category: str | None = None,
        summary: str | None = None,
        keywords: list | None = None,
        lang: str | None = None,
    ) -> tuple[bool, str | None]:
        """Update builder-visible file/Catalog metadata as one source mutation."""
        with self.transaction(immediate=True):
            self._lock_postgres_key("file", url)
            before = self._ready_data_builder_metadata_snapshot(url)
            file_exists = self._conn.execute(
                "SELECT 1 FROM files WHERE url = ?",
                (url,),
            ).fetchone()
            if not file_exists:
                return (False, "file_not_found")

            language = str(lang or "").strip().lower()
            if lang is not None and language not in {"zh", "en"}:
                return (False, "invalid_language")

            catalog_updates = any(
                value is not None for value in (category, summary, keywords)
            ) or bool(language)
            if title is None and not catalog_updates:
                return (False, "no_updates")

            if title is not None:
                self._conn.execute(
                    "UPDATE files SET title = ? WHERE url = ?",
                    (title, url),
                )

            if catalog_updates:
                self._conn.execute(
                    """
                    INSERT INTO catalog_items (file_url, sha256, pipeline_version, status)
                    SELECT url, sha256, 'manual', 'ok' FROM files WHERE url = ?
                    ON CONFLICT(file_url) DO NOTHING
                    """,
                    (url,),
                )
                updates: list[str] = []
                params: list[object] = []
                if category is not None:
                    updates.append("category = ?")
                    params.append(category)
                if summary is not None:
                    updates.append("summary = ?")
                    params.append(summary)
                if keywords is not None:
                    updates.append("keywords = ?")
                    params.append(json.dumps(keywords) if keywords else "")
                if language:
                    raw_metadata = self._conn.execute(
                        "SELECT bilingual_metadata_json FROM catalog_items WHERE file_url = ?",
                        (url,),
                    ).fetchone()
                    metadata = self._decode_bilingual_metadata(
                        raw_metadata[0] if raw_metadata else None
                    )
                    for code in ("zh", "en"):
                        entry = metadata.get(code)
                        if not isinstance(entry, dict):
                            metadata[code] = {}
                    current = metadata[language]
                    if title is not None:
                        current["title"] = title
                    if summary is not None:
                        current["summary"] = summary
                    if keywords is not None:
                        current["keywords"] = keywords
                    if category is not None:
                        for code in ("zh", "en"):
                            metadata[code]["category"] = category
                    updates.append("bilingual_metadata_json = ?")
                    params.append(json.dumps(metadata, ensure_ascii=False))
                elif category is not None:
                    raw_metadata = self._conn.execute(
                        "SELECT bilingual_metadata_json FROM catalog_items WHERE file_url = ?",
                        (url,),
                    ).fetchone()
                    metadata = self._decode_bilingual_metadata(
                        raw_metadata[0] if raw_metadata else None
                    )
                    for code in ("zh", "en"):
                        entry = metadata.get(code)
                        if not isinstance(entry, dict):
                            metadata[code] = {}
                        metadata[code]["category"] = category
                    updates.append("bilingual_metadata_json = ?")
                    params.append(json.dumps(metadata, ensure_ascii=False))
                updates.append("updated_at = CURRENT_TIMESTAMP")
                params.append(url)
                self._conn.execute(
                    f"UPDATE catalog_items SET {', '.join(updates)} WHERE file_url = ?",
                    tuple(params),
                )

            self._mark_ready_data_builder_metadata_change(
                file_url=url,
                before=before,
            )
            return (True, None)

    def update_file_catalog(
        self, url: str, category: str = None, summary: str = None, keywords: list = None
    ) -> tuple[bool, str | None]:
        """Update catalog information for a file.

        Args:
            url: File URL
            category: New category value (optional)
            summary: New summary value (optional)
            keywords: New keywords list (optional)

        Returns:
            Tuple of (success: bool, error_reason: str | None)
            - (True, None) if update succeeded
            - (False, "file_not_found") if file doesn't exist
            - (False, "no_updates") if no update fields were provided
        """
        return self.update_file_metadata(
            url,
            category=category,
            summary=summary,
            keywords=keywords,
        )

    def merge_hub_bilingual_metadata(
        self,
        *,
        url: str,
        file_sha256: str,
        metadata_by_language: dict[str, dict[str, Any]],
    ) -> tuple[str, int]:
        """Fill missing bilingual catalog fields from version-bound Hub metadata."""
        with self.transaction(immediate=True):
            self._lock_postgres_key("file", url)
            before = self._ready_data_builder_metadata_snapshot(url)
            file_row = self._conn.execute(
                "SELECT sha256, deleted_at FROM files WHERE url = ?", (url,)
            ).fetchone()
            if file_row is None or file_row[1]:
                return ("unmatched", 0)
            if str(file_row[0] or "").strip().lower() != str(file_sha256 or "").strip().lower():
                return ("version_changed", 0)

            catalog_row = self._conn.execute(
                "SELECT category, bilingual_metadata_json FROM catalog_items WHERE file_url = ?",
                (url,),
            ).fetchone()
            legacy_category = str(catalog_row[0] or "").strip() if catalog_row else ""
            metadata = self._decode_bilingual_metadata(catalog_row[1] if catalog_row else None)
            for language in ("zh", "en"):
                package = metadata.get(language)
                if not isinstance(package, dict):
                    metadata[language] = {}

            for language in ("zh", "en"):
                source = metadata_by_language.get(language)
                if not isinstance(source, dict):
                    continue
                incoming_binding = source.get("hub_binding")
                existing_binding = metadata[language].get("hub_binding")
                if existing_binding is not None and existing_binding != incoming_binding:
                    return ("conflict", 0)

            hub_categories = {
                str(metadata_by_language[language].get("category") or "").strip()
                for language in ("zh", "en")
                if isinstance(metadata_by_language.get(language), dict)
                and str(metadata_by_language[language].get("category") or "").strip()
            }
            target_categories = {
                str(metadata[language].get("category") or "").strip()
                for language in ("zh", "en")
                if str(metadata[language].get("category") or "").strip()
            }
            if len(target_categories) > 1:
                return ("conflict", 0)
            if legacy_category and target_categories and legacy_category not in target_categories:
                return ("conflict", 0)
            if not legacy_category and not target_categories and len(hub_categories) > 1:
                return ("conflict", 0)
            canonical_category = (
                legacy_category
                or next(iter(target_categories), "")
                or next(iter(hub_categories), "")
            )

            changed = 0
            binding_changed = False
            for language in ("zh", "en"):
                source = metadata_by_language.get(language)
                target = metadata[language]
                language_changed = 0
                if isinstance(source, dict):
                    for field in ("title", "summary"):
                        current = target.get(field)
                        incoming = source.get(field)
                        if (
                            not (isinstance(current, str) and current.strip())
                            and isinstance(incoming, str)
                            and incoming.strip()
                        ):
                            target[field] = incoming.strip()
                            language_changed += 1
                    current_keywords = target.get("keywords")
                    has_keywords = isinstance(current_keywords, list) and any(
                        isinstance(item, str) and item.strip() for item in current_keywords
                    )
                    incoming_keywords = source.get("keywords")
                    if (
                        not has_keywords
                        and isinstance(incoming_keywords, list)
                        and incoming_keywords
                    ):
                        target["keywords"] = [
                            item.strip()
                            for item in incoming_keywords
                            if isinstance(item, str) and item.strip()
                        ]
                        if target["keywords"]:
                            language_changed += 1
                if canonical_category and not str(target.get("category") or "").strip():
                    target["category"] = canonical_category
                    language_changed += 1
                if isinstance(source, dict) and isinstance(source.get("hub_binding"), dict):
                    if target.get("hub_binding") is None:
                        target["hub_binding"] = source["hub_binding"]
                        binding_changed = True
                changed += language_changed

            if canonical_category and legacy_category != canonical_category:
                changed += 1
            package_json = json.dumps(metadata, ensure_ascii=False)
            if changed == 0 and not binding_changed:
                return ("unchanged", 0)

            if catalog_row is None:
                self._conn.execute(
                    "INSERT INTO catalog_items (file_url, sha256, pipeline_version, status, "
                    "category, bilingual_metadata_json, updated_at) "
                    "VALUES (?, ?, 'content-hub-sync', 'ok', ?, ?, CURRENT_TIMESTAMP)",
                    (url, file_sha256, canonical_category or None, package_json),
                )
            else:
                self._conn.execute(
                    "UPDATE catalog_items SET category = CASE "
                    "WHEN TRIM(COALESCE(category, '')) = '' THEN ? ELSE category END, "
                    "bilingual_metadata_json = ?, updated_at = CURRENT_TIMESTAMP "
                    "WHERE file_url = ?",
                    (canonical_category or None, package_json, url),
                )
            self._mark_ready_data_builder_metadata_change(file_url=url, before=before)
            return ("updated", changed)

    def update_file_markdown(
        self, url: str, markdown_content: str, markdown_source: str = "manual"
    ) -> tuple[bool, str | None]:
        """Update markdown content for a file.

        Args:
            url: File URL
            markdown_content: Markdown content to save
            markdown_source: Source of the markdown (manual/converted/original)

        Returns:
            Tuple of (success: bool, error_reason: str | None)
            - (True, None) if update succeeded
            - (False, "file_not_found") if file doesn't exist
        """
        with self.transaction(immediate=True):
            self._lock_postgres_key("file", url)
            before = self._ready_data_builder_metadata_snapshot(url)
            file_exists = self._conn.execute(
                "SELECT 1 FROM files WHERE url = ?",
                (url,),
            ).fetchone()
            if not file_exists:
                return (False, "file_not_found")
            self._conn.execute(
                """
                INSERT INTO catalog_items (file_url, sha256, pipeline_version, status)
                SELECT url, sha256, 'manual', 'ok' FROM files WHERE url = ?
                ON CONFLICT(file_url) DO NOTHING
                """,
                (url,),
            )
            self._conn.execute(
                """
                UPDATE catalog_items
                SET markdown_content = ?,
                    markdown_updated_at = CURRENT_TIMESTAMP,
                    markdown_source = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE file_url = ?
                """,
                (markdown_content, markdown_source, url),
            )
            self._mark_ready_data_builder_metadata_change(
                file_url=url,
                before=before,
            )
            return (True, None)

    def record_markdown_terminal_source_state(
        self,
        *,
        file_url: str,
        terminal_code: str,
        source_fingerprint: str,
    ) -> None:
        """Persist a terminal Markdown preflight outcome for one source state."""
        self._conn.execute(
            """
            INSERT INTO markdown_terminal_source_state (
                file_url, terminal_code, source_fingerprint, updated_at
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(file_url) DO UPDATE SET
                terminal_code=excluded.terminal_code,
                source_fingerprint=excluded.source_fingerprint,
                updated_at=excluded.updated_at
            """,
            (file_url, terminal_code, source_fingerprint, self.now()),
        )
        self._maybe_commit()

    def clear_markdown_terminal_source_state(self, file_url: str) -> None:
        """Clear stale terminal state once a source is eligible again."""
        self._conn.execute(
            "DELETE FROM markdown_terminal_source_state WHERE file_url = ?",
            (file_url,),
        )
        self._maybe_commit()

    def get_file_markdown(self, url: str) -> dict | None:
        """Get markdown content for a file.

        Args:
            url: File URL

        Returns:
            Dict with markdown_content, markdown_updated_at, markdown_source or None
        """
        cur = self._conn.execute(
            """
            SELECT markdown_content, markdown_updated_at, markdown_source
            FROM catalog_items
            WHERE file_url = ?
            """,
            (url,),
        )
        row = cur.fetchone()

        if not row:
            return None

        return {
            "markdown_content": row[0],
            "markdown_updated_at": row[1],
            "markdown_source": row[2],
        }

    @staticmethod
    def _utcnow_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _parse_iso_to_utc(value: str | None) -> datetime | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        text = raw.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except Exception:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def create_chunk_profile(
        self,
        *,
        name: str,
        chunk_size: int,
        chunk_overlap: int,
        splitter: str = "semantic",
        tokenizer: str = "cl100k_base",
        version: str = "v1",
        metadata: dict[str, Any] | None = None,
        upsert: bool = True,
    ) -> dict[str, Any]:
        """Create (or reuse) a chunk profile."""
        normalized_name = str(name or "").strip()
        payload = {
            "chunk_size": int(chunk_size),
            "chunk_overlap": int(chunk_overlap),
            "splitter": str(splitter or "semantic"),
            "tokenizer": str(tokenizer or "cl100k_base"),
            "version": str(version or "v1"),
            "metadata": metadata or {},
        }
        config_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        config_hash = hashlib.sha256(config_json.encode("utf-8")).hexdigest()

        # Enforce unique profile names (case-insensitive).
        if normalized_name:
            same_name = self._conn.execute(
                """
                SELECT profile_id, name, chunk_size, chunk_overlap, splitter, tokenizer, version,
                       config_hash, config_json, created_at, updated_at
                FROM chunk_profiles
                WHERE LOWER(name) = LOWER(?)
                LIMIT 1
                """,
                (normalized_name,),
            ).fetchone()
            if same_name:
                if same_name[7] != config_hash:
                    raise ValueError(f"chunk profile name already exists: {normalized_name}")
                return {
                    "profile_id": same_name[0],
                    "name": same_name[1],
                    "chunk_size": same_name[2],
                    "chunk_overlap": same_name[3],
                    "splitter": same_name[4],
                    "tokenizer": same_name[5],
                    "version": same_name[6],
                    "config_hash": same_name[7],
                    "config_json": same_name[8],
                    "created_at": same_name[9],
                    "updated_at": same_name[10],
                }

        existing = self._conn.execute(
            """
            SELECT profile_id, name, chunk_size, chunk_overlap, splitter, tokenizer, version,
                   config_hash, config_json, created_at, updated_at
            FROM chunk_profiles
            WHERE config_hash = ?
            LIMIT 1
            """,
            (config_hash,),
        ).fetchone()
        if existing:
            return {
                "profile_id": existing[0],
                "name": existing[1],
                "chunk_size": existing[2],
                "chunk_overlap": existing[3],
                "splitter": existing[4],
                "tokenizer": existing[5],
                "version": existing[6],
                "config_hash": existing[7],
                "config_json": existing[8],
                "created_at": existing[9],
                "updated_at": existing[10],
            }

        profile_id = f"cp_{uuid.uuid4().hex}"
        now = self._utcnow_iso()
        self._conn.execute(
            """
            INSERT INTO chunk_profiles (
                profile_id, name, config_hash, config_json, chunk_size, chunk_overlap,
                splitter, tokenizer, version, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile_id,
                normalized_name or profile_id,
                config_hash,
                config_json,
                payload["chunk_size"],
                payload["chunk_overlap"],
                payload["splitter"],
                payload["tokenizer"],
                payload["version"],
                now,
                now,
            ),
        )
        self._maybe_commit()
        return {
            "profile_id": profile_id,
            "name": normalized_name or profile_id,
            "chunk_size": payload["chunk_size"],
            "chunk_overlap": payload["chunk_overlap"],
            "splitter": payload["splitter"],
            "tokenizer": payload["tokenizer"],
            "version": payload["version"],
            "config_hash": config_hash,
            "config_json": config_json,
            "created_at": now,
            "updated_at": now,
        }

    def list_chunk_profiles(self) -> list[dict[str, Any]]:
        cur = self._conn.execute("""
            SELECT profile_id, name, chunk_size, chunk_overlap, splitter, tokenizer, version,
                   config_hash, config_json, created_at, updated_at
            FROM chunk_profiles
            ORDER BY updated_at DESC, created_at DESC
            """)
        rows = []
        for row in cur.fetchall():
            rows.append(
                {
                    "profile_id": row[0],
                    "name": row[1],
                    "chunk_size": row[2],
                    "chunk_overlap": row[3],
                    "splitter": row[4],
                    "tokenizer": row[5],
                    "version": row[6],
                    "config_hash": row[7],
                    "config_json": row[8],
                    "created_at": row[9],
                    "updated_at": row[10],
                }
            )
        return rows

    def get_chunk_profile(self, profile_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT profile_id, name, chunk_size, chunk_overlap, splitter, tokenizer, version,
                   config_hash, config_json, created_at, updated_at
            FROM chunk_profiles
            WHERE profile_id = ?
            LIMIT 1
            """,
            (profile_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "profile_id": row[0],
            "name": row[1],
            "chunk_size": row[2],
            "chunk_overlap": row[3],
            "splitter": row[4],
            "tokenizer": row[5],
            "version": row[6],
            "config_hash": row[7],
            "config_json": row[8],
            "created_at": row[9],
            "updated_at": row[10],
        }

    def delete_chunk_profile(self, profile_id: str) -> dict[str, Any] | None:
        existing = self.get_chunk_profile(profile_id)
        if not existing:
            return None

        chunk_set_count = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM file_chunk_sets WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()[0]
        )
        binding_count = int(
            self._conn.execute(
                """
                SELECT COUNT(*)
                FROM kb_chunk_bindings
                WHERE chunk_set_id IN (
                    SELECT chunk_set_id
                    FROM file_chunk_sets
                    WHERE profile_id = ?
                )
                """,
                (profile_id,),
            ).fetchone()[0]
        )

        self._conn.execute(
            "DELETE FROM chunk_profiles WHERE profile_id = ?",
            (profile_id,),
        )
        self._maybe_commit()

        return {
            "profile_id": profile_id,
            "name": existing["name"],
            "deleted": True,
            "deleted_chunk_sets": chunk_set_count,
            "deleted_bindings": binding_count,
        }

    def get_or_create_file_chunk_set(
        self,
        *,
        file_url: str,
        profile_id: str,
        markdown_hash: str,
        profile_config_hash: str | None = None,
        status: str = "building",
    ) -> dict[str, Any]:
        actual_profile_config_hash = str(profile_config_hash or "").strip()
        if not actual_profile_config_hash:
            profile = self.get_chunk_profile(profile_id)
            actual_profile_config_hash = str((profile or {}).get("config_hash") or "")
        if not actual_profile_config_hash:
            raise ValueError("profile_config_hash is required")
        existing = self._conn.execute(
            """
            SELECT chunk_set_id, file_url, profile_id, markdown_hash, profile_config_hash,
                   status, chunk_count, created_at, updated_at
            FROM file_chunk_sets
            WHERE file_url = ? AND markdown_hash = ? AND profile_id = ?
              AND profile_config_hash = ?
            LIMIT 1
            """,
            (file_url, markdown_hash, profile_id, actual_profile_config_hash),
        ).fetchone()
        if existing:
            return {
                "chunk_set_id": existing[0],
                "file_url": existing[1],
                "profile_id": existing[2],
                "markdown_hash": existing[3],
                "profile_config_hash": existing[4],
                "status": existing[5],
                "chunk_count": existing[6],
                "created_at": existing[7],
                "updated_at": existing[8],
                "created": False,
            }

        now = self._utcnow_iso()
        chunk_set_id = f"cs_{uuid.uuid4().hex}"
        self._conn.execute(
            """
            INSERT INTO file_chunk_sets (
                chunk_set_id, file_url, profile_id, markdown_hash, profile_config_hash,
                status, chunk_count, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                chunk_set_id,
                file_url,
                profile_id,
                markdown_hash,
                actual_profile_config_hash,
                status,
                now,
                now,
            ),
        )
        if not self._schema_only and self._conn.table_exists("report_chunk_versions"):
            from ai_actuarial.report_material_site import chunk_source_version

            local = self.get_file_with_catalog(file_url)
            proof = chunk_source_version(self, local, markdown_hash)
            if proof:
                self._conn.execute(
                    "INSERT INTO report_chunk_versions (chunk_set_id, payload) VALUES (?, CAST(? AS jsonb))",
                    (chunk_set_id, json.dumps(proof)),
                )
        self._maybe_commit()
        return {
            "chunk_set_id": chunk_set_id,
            "file_url": file_url,
            "profile_id": profile_id,
            "markdown_hash": markdown_hash,
            "profile_config_hash": actual_profile_config_hash,
            "status": status,
            "chunk_count": 0,
            "created_at": now,
            "updated_at": now,
            "created": True,
        }

    def replace_global_chunks(
        self,
        *,
        chunk_set_id: str,
        chunks: list[dict[str, Any]],
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Insert chunks for one chunk set.

        When overwrite=False and existing chunks are present, this method keeps existing
        records and returns current counts without modification.
        """
        with self.transaction(immediate=True):
            parent = self._conn.execute(
                "SELECT status FROM file_chunk_sets WHERE chunk_set_id = ? FOR UPDATE",
                (chunk_set_id,),
            ).fetchone()
            if parent is None:
                raise ValueError("chunk set not found")
            current_rows = self._conn.execute(
                """
                SELECT chunk_index, chunk_id, content, token_count, section_hierarchy
                FROM global_chunks
                WHERE chunk_set_id = ?
                ORDER BY chunk_index, chunk_id
                """,
                (chunk_set_id,),
            ).fetchall()
            current_chunks = tuple(
                (
                    int(row[0]),
                    str(row[1]),
                    str(row[2]),
                    int(row[3] or 0),
                    row[4],
                )
                for row in current_rows
            )
            current_n = len(current_chunks)
            if str(parent[0] or "") == "ready":
                if current_n == 0:
                    raise ValueError("ready chunk set has no persisted chunks and is immutable")
                return {
                    "chunk_set_id": chunk_set_id,
                    "chunk_count": current_n,
                    "replaced": False,
                    "inserted": 0,
                }
            if current_n > 0:
                return {
                    "chunk_set_id": chunk_set_id,
                    "chunk_count": current_n,
                    "replaced": False,
                    "inserted": 0,
                }

            final_chunks_by_index: dict[int, tuple[int, str, str, int, Any]] = {}
            for idx, chunk in enumerate(chunks):
                chunk_data = chunk or {}
                section_hierarchy = chunk_data.get("section_hierarchy")
                if isinstance(section_hierarchy, (int, float)):
                    section_hierarchy = self._conn.execute(
                        "SELECT CAST(? AS TEXT)",
                        (section_hierarchy,),
                    ).fetchone()[0]
                elif isinstance(section_hierarchy, (bytes, bytearray, memoryview)):
                    section_hierarchy = bytes(section_hierarchy)
                chunk_index = int(
                    chunk_data.get("chunk_index")
                    if chunk_data.get("chunk_index") is not None
                    else idx
                )
                final_chunks_by_index[chunk_index] = (
                    chunk_index,
                    f"{chunk_set_id}:{chunk_index}",
                    str(chunk_data.get("content") or ""),
                    int(chunk_data.get("token_count") or 0),
                    section_hierarchy,
                )
            final_chunks = tuple(
                final_chunks_by_index[chunk_index] for chunk_index in sorted(final_chunks_by_index)
            )
            if final_chunks == current_chunks:
                return {
                    "chunk_set_id": chunk_set_id,
                    "chunk_count": current_n,
                    "replaced": False,
                    "inserted": 0,
                }

            affected_kb_ids = self._ready_data_chunk_content_affected_kb_ids(
                chunk_set_id=chunk_set_id,
            )
            if current_n > 0:
                self._conn.execute(
                    "DELETE FROM global_chunks WHERE chunk_set_id = ?", (chunk_set_id,)
                )

            now = self._utcnow_iso()
            for chunk_index, chunk_id, content, token_count, section_hierarchy in final_chunks:
                content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                self._conn.execute(
                    """
                    INSERT INTO global_chunks (
                        chunk_id, chunk_set_id, chunk_index, content, token_count,
                        section_hierarchy, content_hash, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk_id,
                        chunk_set_id,
                        chunk_index,
                        content,
                        token_count,
                        section_hierarchy,
                        content_hash,
                        now,
                    ),
                )

            inserted = len(final_chunks)

            self._conn.execute(
                """
                UPDATE file_chunk_sets
                SET chunk_count = ?, status = 'ready', updated_at = ?
                WHERE chunk_set_id = ?
                """,
                (inserted, now, chunk_set_id),
            )

            reason = (
                "source_invalidated"
                if current_n > 0 and not final_chunks
                else "chunk_content_updated"
            )
            for kb_id in affected_kb_ids:
                self.mark_agentic_ready_source_event_for_kb(
                    kb_id=kb_id,
                    reason=reason,
                )

        return {
            "chunk_set_id": chunk_set_id,
            "chunk_count": inserted,
            "replaced": current_n > 0,
            "inserted": inserted,
        }

    def _ready_data_chunk_content_affected_kb_ids(
        self,
        *,
        chunk_set_id: str,
    ) -> tuple[str, ...]:
        """Return KBs whose exact builder input includes one chunk set."""
        if not self._table_exists("rag_knowledge_bases") or not self._table_exists("rag_kb_files"):
            return ()
        rows = self._conn.execute(
            """
            SELECT DISTINCT kb.kb_id
            FROM file_chunk_sets target
            JOIN files f ON f.url = target.file_url
            JOIN catalog_items c
              ON c.file_url = target.file_url
             AND c.status = 'ok'
            JOIN rag_kb_files kf ON kf.file_url = target.file_url
            JOIN rag_knowledge_bases kb ON kb.kb_id = kf.kb_id
            WHERE target.chunk_set_id = ?
              AND (
                EXISTS (
                    SELECT 1
                    FROM kb_chunk_bindings selected
                    JOIN rag_kb_files selected_kf
                      ON selected_kf.kb_id = selected.kb_id
                     AND selected_kf.file_url = selected.file_url
                    JOIN catalog_items selected_c
                      ON selected_c.file_url = selected.file_url
                     AND selected_c.status = 'ok'
                    JOIN file_chunk_sets selected_fcs
                      ON selected_fcs.chunk_set_id = selected.chunk_set_id
                     AND selected_fcs.file_url = selected.file_url
                    WHERE selected.kb_id = kb.kb_id
                      AND selected.file_url = target.file_url
                      AND selected.chunk_set_id = target.chunk_set_id
                )
                OR NOT EXISTS (
                    SELECT 1
                    FROM kb_chunk_bindings bound
                    JOIN rag_kb_files bound_kf
                      ON bound_kf.kb_id = bound.kb_id
                     AND bound_kf.file_url = bound.file_url
                    JOIN catalog_items bound_c
                      ON bound_c.file_url = bound.file_url
                     AND bound_c.status = 'ok'
                    JOIN file_chunk_sets bound_fcs
                      ON bound_fcs.chunk_set_id = bound.chunk_set_id
                     AND bound_fcs.file_url = bound.file_url
                    WHERE bound.kb_id = kb.kb_id
                )
              )
            ORDER BY kb.kb_id
            """,
            (chunk_set_id,),
        ).fetchall()
        return tuple(str(row[0]) for row in rows if row[0])

    def list_file_chunk_sets(self, file_url: str) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            """
            SELECT
                s.chunk_set_id,
                s.file_url,
                s.profile_id,
                p.name,
                p.chunk_size,
                p.chunk_overlap,
                p.splitter,
                p.tokenizer,
                p.version,
                s.markdown_hash,
                s.profile_config_hash,
                s.status,
                s.chunk_count,
                s.created_at,
                s.updated_at,
                (
                    SELECT COUNT(*)
                    FROM kb_chunk_bindings b
                    WHERE b.chunk_set_id = s.chunk_set_id
                ) AS bound_kb_count
            FROM file_chunk_sets s
            JOIN chunk_profiles p ON p.profile_id = s.profile_id
            WHERE s.file_url = ?
            ORDER BY s.updated_at DESC, s.created_at DESC
            """,
            (file_url,),
        )
        out: list[dict[str, Any]] = []
        for row in cur.fetchall():
            out.append(
                {
                    "chunk_set_id": row[0],
                    "file_url": row[1],
                    "profile_id": row[2],
                    "profile_name": row[3],
                    "chunk_size": row[4],
                    "chunk_overlap": row[5],
                    "splitter": row[6],
                    "tokenizer": row[7],
                    "version": row[8],
                    "markdown_hash": row[9],
                    "profile_config_hash": row[10],
                    "status": row[11],
                    "chunk_count": row[12],
                    "created_at": row[13],
                    "updated_at": row[14],
                    "bound_kb_count": row[15] or 0,
                }
            )
        return out

    def list_chunks_for_embedding(
        self,
        chunk_set_ids: Iterable[str],
    ) -> list[dict[str, Any]]:
        ids = list(
            dict.fromkeys(str(value).strip() for value in chunk_set_ids if str(value).strip())
        )
        if not ids:
            return []
        rows = self._conn.execute(
            f"""
            SELECT
                g.chunk_id, g.chunk_set_id, g.chunk_index, g.content, g.content_hash,
                s.file_url, s.profile_id, s.markdown_hash, s.profile_config_hash
            FROM global_chunks g
            JOIN file_chunk_sets s ON s.chunk_set_id = g.chunk_set_id
            WHERE g.chunk_set_id IN ({",".join("?" for _ in ids)})
              AND s.status = 'ready'
            ORDER BY s.file_url, g.chunk_set_id, g.chunk_index
            """,
            tuple(ids),
        ).fetchall()
        return [
            {
                "chunk_id": row[0],
                "chunk_set_id": row[1],
                "chunk_index": int(row[2]),
                "content": row[3],
                "content_hash": row[4],
                "file_url": row[5],
                "profile_id": row[6],
                "markdown_hash": row[7],
                "profile_config_hash": row[8],
            }
            for row in rows
        ]

    @staticmethod
    def _valid_embedding_vector(value: Any, dimension: int) -> bool:
        return bool(
            isinstance(value, list)
            and value
            and len(value) == dimension
            and all(
                isinstance(item, (int, float))
                and not isinstance(item, bool)
                and math.isfinite(float(item))
                for item in value
            )
        )

    def read_valid_chunk_embeddings(
        self,
        chunk_ids: Iterable[str],
        *,
        identity: Mapping[str, Any],
    ) -> dict[str, Any]:
        ids = list(dict.fromkeys(str(value).strip() for value in chunk_ids if str(value).strip()))
        if not ids:
            return {"valid": {}, "invalid_chunk_ids": [], "missing_chunk_ids": []}
        key = str(identity.get("embedding_identity_key") or "")
        provider = str(identity.get("provider") or "")
        model = str(identity.get("model") or "")
        dimension = int(identity.get("dimension") or 0)
        config_fingerprint = str(identity.get("config_fingerprint") or "")
        rows = self._conn.execute(
            f"""
            SELECT chunk_id, embedding_provider, embedding_model, dimension,
                   config_fingerprint,
                   CASE
                       WHEN octet_length(vector_json) <= ? THEN vector_json
                       ELSE NULL
                   END AS bounded_vector_json,
                   octet_length(vector_json) AS vector_json_bytes,
                   status
            FROM chunk_embeddings
            WHERE embedding_identity_key = ?
              AND chunk_id IN ({",".join("?" for _ in ids)})
            """,
            (MAX_EMBEDDING_VECTOR_JSON_BYTES, key, *ids),
        ).fetchall()
        by_id = {str(row[0]): row for row in rows}
        valid: dict[str, list[float]] = {}
        invalid: list[str] = []
        missing: list[str] = []
        for chunk_id in ids:
            row = by_id.get(chunk_id)
            if row is None:
                missing.append(chunk_id)
                continue
            vector_json = row[5]
            vector_json_bytes = int(row[6] or 0)
            metadata_valid = (
                str(row[1]) == provider
                and str(row[2]) == model
                and int(row[3] or 0) == dimension
                and str(row[4]) == config_fingerprint
                and str(row[7]) == "ready"
            )
            if (
                not metadata_valid
                or vector_json is None
                or vector_json_bytes > MAX_EMBEDDING_VECTOR_JSON_BYTES
            ):
                invalid.append(chunk_id)
                continue
            try:
                vector = json.loads(str(vector_json))
            except (TypeError, ValueError, json.JSONDecodeError):
                invalid.append(chunk_id)
                continue
            if not self._valid_embedding_vector(vector, dimension):
                invalid.append(chunk_id)
                continue
            valid[chunk_id] = [float(item) for item in vector]
        return {
            "valid": valid,
            "invalid_chunk_ids": invalid,
            "missing_chunk_ids": missing,
        }

    def batch_upsert_chunk_embeddings(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        identity: Mapping[str, Any],
    ) -> int:
        prepared: list[tuple[Any, ...]] = []
        now = self._utcnow_iso()
        dimension = int(identity.get("dimension") or 0)
        for row in rows:
            chunk_id = str(row.get("chunk_id") or "").strip()
            vector = row.get("vector")
            if not chunk_id or not self._valid_embedding_vector(vector, dimension):
                raise ValueError("invalid embedding row")
            vector_json = json.dumps(
                [float(item) for item in vector],
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            if len(vector_json.encode("utf-8")) > MAX_EMBEDDING_VECTOR_JSON_BYTES:
                raise ValueError("embedding vector exceeds storage size limit")
            prepared.append(
                (
                    chunk_id,
                    str(identity.get("embedding_identity_key") or ""),
                    str(identity.get("provider") or ""),
                    str(identity.get("model") or ""),
                    dimension,
                    str(identity.get("config_fingerprint") or ""),
                    vector_json,
                    now,
                    now,
                    now,
                )
            )
        if not prepared:
            return 0
        with self.transaction(immediate=True):
            self._conn.executemany(
                """
                INSERT INTO chunk_embeddings (
                    chunk_id, embedding_identity_key, embedding_provider,
                    embedding_model, dimension, config_fingerprint, vector_json,
                    status, created_at, updated_at, validated_at, failure_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?, NULL)
                ON CONFLICT(chunk_id, embedding_identity_key) DO UPDATE SET
                    embedding_provider = excluded.embedding_provider,
                    embedding_model = excluded.embedding_model,
                    dimension = excluded.dimension,
                    config_fingerprint = excluded.config_fingerprint,
                    vector_json = excluded.vector_json,
                    status = 'ready',
                    updated_at = excluded.updated_at,
                    validated_at = excluded.validated_at,
                    failure_reason = NULL
                """,
                prepared,
            )
        return len(prepared)

    def embedding_coverage(
        self,
        *,
        chunk_set_ids: Iterable[str],
        identity: Mapping[str, Any],
    ) -> dict[str, Any]:
        chunks = self.list_chunks_for_embedding(chunk_set_ids)
        validation = self.read_valid_chunk_embeddings(
            [str(chunk["chunk_id"]) for chunk in chunks],
            identity=identity,
        )
        invalid = set(validation["invalid_chunk_ids"])
        missing = set(validation["missing_chunk_ids"])
        per_file: dict[str, dict[str, Any]] = {}
        for chunk in chunks:
            file_url = str(chunk["file_url"])
            row = per_file.setdefault(
                file_url,
                {
                    "file_url": file_url,
                    "expected_count": 0,
                    "ready_count": 0,
                    "missing": 0,
                    "invalid": 0,
                },
            )
            row["expected_count"] += 1
            chunk_id = str(chunk["chunk_id"])
            if chunk_id in invalid:
                row["invalid"] += 1
            elif chunk_id in missing:
                row["missing"] += 1
            else:
                row["ready_count"] += 1
        return {
            "expected_count": len(chunks),
            "ready_count": len(validation["valid"]),
            "missing": len(missing),
            "invalid": len(invalid),
            "per_file": list(per_file.values()),
        }

    def bind_chunk_set_to_kb(
        self,
        *,
        kb_id: str,
        file_url: str,
        chunk_set_id: str,
        bound_by: str = "system",
        binding_mode: str = "pin",
    ) -> dict[str, Any]:
        """Bind one chunk set to one KB.

        binding_mode:
            - pin: fixed chunk_set_id for this binding
            - follow_latest: auto-track latest chunk_set for same file/profile
        """
        mode = str(binding_mode or "pin").strip().lower()
        if mode not in {"pin", "follow_latest"}:
            raise ValueError("binding_mode must be 'pin' or 'follow_latest'")
        with self.transaction(immediate=True):
            self._lock_postgres_key("file-binding", file_url)
            # Validate chunk_set belongs to this file and get profile relation.
            rel = self._conn.execute(
                """
                SELECT file_url, profile_id
                FROM file_chunk_sets
                WHERE chunk_set_id = ?
                LIMIT 1
                """,
                (chunk_set_id,),
            ).fetchone()
            if not rel:
                raise ValueError("chunk_set_id not found")
            if (rel[0] or "") != file_url:
                raise ValueError("chunk_set_id does not belong to the specified file_url")
            target_profile_id = (rel[1] or "") if mode == "follow_latest" else None
            before_has_selection = self._has_ready_data_bound_chunk_selection(kb_id)
            before_selection = self._ready_data_bound_chunk_selection(
                kb_id,
                file_url=file_url,
            )
            now = self._utcnow_iso()

            # A KB ready index represents one complete effective selection per
            # member file. Rebinding replaces the previous active selection;
            # immutable chunk sets themselves remain available for pinning.
            self._conn.execute(
                """
                DELETE FROM kb_chunk_bindings
                WHERE kb_id = ? AND file_url = ? AND chunk_set_id != ?
                """,
                (kb_id, file_url, chunk_set_id),
            )

            exists = self._conn.execute(
                """
                SELECT binding_mode, COALESCE(target_profile_id, '')
                FROM kb_chunk_bindings
                WHERE kb_id = ? AND file_url = ? AND chunk_set_id = ?
                LIMIT 1
                """,
                (kb_id, file_url, chunk_set_id),
            ).fetchone()
            if exists:
                current_mode = (exists[0] or "pin").strip().lower()
                current_target_profile = exists[1] or ""
                if current_mode != mode or current_target_profile != (target_profile_id or ""):
                    self._conn.execute(
                        """
                        UPDATE kb_chunk_bindings
                        SET bound_at = ?, bound_by = ?, binding_mode = ?, target_profile_id = ?
                        WHERE kb_id = ? AND file_url = ? AND chunk_set_id = ?
                        """,
                        (now, bound_by, mode, target_profile_id, kb_id, file_url, chunk_set_id),
                    )
                response = {
                    "kb_id": kb_id,
                    "file_url": file_url,
                    "chunk_set_id": chunk_set_id,
                    "binding_mode": mode,
                    "target_profile_id": target_profile_id or "",
                    "created": False,
                }
            else:
                self._conn.execute(
                    """
                    INSERT INTO kb_chunk_bindings (
                        kb_id, file_url, chunk_set_id, bound_at, bound_by, binding_mode, target_profile_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (kb_id, file_url, chunk_set_id, now, bound_by, mode, target_profile_id),
                )
                response = {
                    "kb_id": kb_id,
                    "file_url": file_url,
                    "chunk_set_id": chunk_set_id,
                    "binding_mode": mode,
                    "target_profile_id": target_profile_id or "",
                    "created": True,
                }

            after_selection = self._ready_data_bound_chunk_selection(
                kb_id,
                file_url=file_url,
            )
            self._mark_ready_data_binding_selection_change(
                kb_id=kb_id,
                before_has_selection=before_has_selection,
                before=before_selection,
                after=after_selection,
            )
        return response

    def sync_follow_latest_bindings_for_chunk_set(
        self,
        *,
        file_url: str,
        profile_id: str,
        chunk_set_id: str,
        bound_by: str = "system_follow_latest",
    ) -> dict[str, Any]:
        """Move follow_latest bindings to the newest chunk_set for same file/profile."""
        matching_rows_sql = """
            SELECT kb_id, file_url, chunk_set_id
            FROM kb_chunk_bindings
            WHERE file_url = ?
              AND binding_mode = 'follow_latest'
              AND COALESCE(target_profile_id, '') = ?
              AND chunk_set_id != ?
        """
        matching_params = (file_url, profile_id, chunk_set_id)
        noop_response = {
            "file_url": file_url,
            "profile_id": profile_id,
            "chunk_set_id": chunk_set_id,
            "synced_bindings": 0,
            "affected_kb_ids": [],
        }
        if not self._conn.execute(
            f"{matching_rows_sql} LIMIT 1",
            matching_params,
        ).fetchone():
            return noop_response

        affected_kb_ids: set[str] = set()
        synced = 0
        with self.transaction(immediate=True):
            self._lock_postgres_key("file-binding", file_url)
            rows = self._conn.execute(matching_rows_sql, matching_params).fetchall()
            if not rows:
                return noop_response

            target = self._conn.execute(
                """
                SELECT file_url, profile_id
                FROM file_chunk_sets
                WHERE chunk_set_id = ?
                LIMIT 1
                """,
                (chunk_set_id,),
            ).fetchone()
            if not target:
                raise ValueError("chunk_set_id not found")
            if (target[0] or "") != file_url or (target[1] or "") != profile_id:
                raise ValueError(
                    "chunk_set_id does not belong to the specified file_url/profile_id"
                )

            candidate_kb_ids = {str(row[0] or "") for row in rows if str(row[0] or "")}
            before_has_selections = {
                kb_id: self._has_ready_data_bound_chunk_selection(kb_id)
                for kb_id in candidate_kb_ids
            }
            before_selections = {
                kb_id: self._ready_data_bound_chunk_selection(
                    kb_id,
                    file_url=file_url,
                )
                for kb_id in candidate_kb_ids
            }
            now = self._utcnow_iso()
            for row in rows:
                kb_id = str(row[0] or "")
                old_chunk_set_id = str(row[2] or "")
                if not kb_id or not old_chunk_set_id:
                    continue

                target_exists = self._conn.execute(
                    """
                    SELECT 1
                    FROM kb_chunk_bindings
                    WHERE kb_id = ? AND file_url = ? AND chunk_set_id = ?
                    LIMIT 1
                    """,
                    (kb_id, file_url, chunk_set_id),
                ).fetchone()

                if target_exists:
                    self._conn.execute(
                        """
                        UPDATE kb_chunk_bindings
                        SET bound_at = ?, bound_by = ?, binding_mode = 'follow_latest', target_profile_id = ?
                        WHERE kb_id = ? AND file_url = ? AND chunk_set_id = ?
                        """,
                        (now, bound_by, profile_id, kb_id, file_url, chunk_set_id),
                    )
                else:
                    self._conn.execute(
                        """
                        INSERT INTO kb_chunk_bindings (
                            kb_id, file_url, chunk_set_id, bound_at, bound_by, binding_mode, target_profile_id
                        )
                        VALUES (?, ?, ?, ?, ?, 'follow_latest', ?)
                        """,
                        (kb_id, file_url, chunk_set_id, now, bound_by, profile_id),
                    )
                self._conn.execute(
                    """
                    DELETE FROM kb_chunk_bindings
                    WHERE kb_id = ? AND file_url = ? AND chunk_set_id = ?
                    """,
                    (kb_id, file_url, old_chunk_set_id),
                )
                synced += 1
                affected_kb_ids.add(kb_id)

            for kb_id in sorted(affected_kb_ids):
                self._mark_ready_data_binding_selection_change(
                    kb_id=kb_id,
                    before_has_selection=before_has_selections[kb_id],
                    before=before_selections[kb_id],
                    after=self._ready_data_bound_chunk_selection(
                        kb_id,
                        file_url=file_url,
                    ),
                )

        return {
            "file_url": file_url,
            "profile_id": profile_id,
            "chunk_set_id": chunk_set_id,
            "synced_bindings": synced,
            "affected_kb_ids": sorted(affected_kb_ids),
        }

    def _ready_data_bound_chunk_selection(
        self,
        kb_id: str,
        *,
        file_url: str | None = None,
    ) -> frozenset[tuple[str, str]]:
        """Return bindings that can select the builder's bound-chunk mode for one KB."""
        if not self._table_exists("rag_knowledge_bases") or not self._table_exists("rag_kb_files"):
            return frozenset()
        file_filter = " AND b.file_url = ?" if file_url is not None else ""
        params: tuple[str, ...] = (kb_id, file_url) if file_url is not None else (kb_id,)
        rows = self._conn.execute(
            f"""
            SELECT DISTINCT b.file_url, b.chunk_set_id
            FROM kb_chunk_bindings b
            JOIN rag_knowledge_bases kb ON kb.kb_id = b.kb_id
            JOIN rag_kb_files kf
              ON kf.kb_id = b.kb_id
             AND kf.file_url = b.file_url
            JOIN catalog_items c
              ON c.file_url = b.file_url
             AND c.status = 'ok'
            JOIN file_chunk_sets fcs
              ON fcs.chunk_set_id = b.chunk_set_id
             AND fcs.file_url = b.file_url
            WHERE b.kb_id = ?
            {file_filter}
            """,
            params,
        ).fetchall()
        return frozenset(
            (str(row[0] or ""), str(row[1] or "")) for row in rows if row[0] and row[1]
        )

    def _has_ready_data_bound_chunk_selection(self, kb_id: str) -> bool:
        if not self._table_exists("rag_knowledge_bases") or not self._table_exists("rag_kb_files"):
            return False
        return bool(
            self._conn.execute(
                """
                SELECT 1
                FROM kb_chunk_bindings b
                JOIN rag_knowledge_bases kb ON kb.kb_id = b.kb_id
                JOIN rag_kb_files kf
                  ON kf.kb_id = b.kb_id
                 AND kf.file_url = b.file_url
                JOIN catalog_items c
                  ON c.file_url = b.file_url
                 AND c.status = 'ok'
                JOIN file_chunk_sets fcs
                  ON fcs.chunk_set_id = b.chunk_set_id
                 AND fcs.file_url = b.file_url
                WHERE b.kb_id = ?
                LIMIT 1
                """,
                (kb_id,),
            ).fetchone()
        )

    def _mark_ready_data_binding_selection_change(
        self,
        *,
        kb_id: str,
        before_has_selection: bool,
        before: frozenset[tuple[str, str]],
        after: frozenset[tuple[str, str]],
    ) -> None:
        if before == after:
            return
        reason = (
            "access_scope_restricted"
            if not before_has_selection and after
            else "chunk_binding_updated"
        )
        self.mark_agentic_ready_source_event_for_kb(kb_id=kb_id, reason=reason)

    def get_kb_composition_status(self, kb_id: str) -> dict[str, Any]:
        self._ensure_rag_kb_embedding_columns()
        binding_file_count = int(
            self._conn.execute(
                "SELECT COUNT(DISTINCT file_url) FROM kb_chunk_bindings WHERE kb_id = ?",
                (kb_id,),
            ).fetchone()[0]
            or 0
        )
        chunk_set_count = int(
            self._conn.execute(
                "SELECT COUNT(DISTINCT chunk_set_id) FROM kb_chunk_bindings WHERE kb_id = ?",
                (kb_id,),
            ).fetchone()[0]
            or 0
        )
        latest = self._conn.execute(
            """
            SELECT embedding_provider, embedding_model, embedding_dimension, index_type, status, chunk_count, built_at, created_at
            FROM kb_index_versions
            WHERE kb_id = ?
            ORDER BY COALESCE(built_at, created_at) DESC
            LIMIT 1
            """,
            (kb_id,),
        ).fetchone()
        latest_binding_at = self._conn.execute(
            """
            SELECT MAX(bound_at)
            FROM kb_chunk_bindings
            WHERE kb_id = ?
            """,
            (kb_id,),
        ).fetchone()[0]
        mode_counts = self._conn.execute(
            """
            SELECT
                SUM(CASE WHEN binding_mode = 'follow_latest' THEN 1 ELSE 0 END) AS follow_latest_count,
                SUM(CASE WHEN binding_mode = 'pin' OR binding_mode IS NULL THEN 1 ELSE 0 END) AS pin_count
            FROM kb_chunk_bindings
            WHERE kb_id = ?
            """,
            (kb_id,),
        ).fetchone()
        follow_latest_count = int((mode_counts[0] or 0) if mode_counts else 0)
        pin_count = int((mode_counts[1] or 0) if mode_counts else 0)
        outdated_binding_count = int(
            self._conn.execute(
                """
                SELECT COUNT(*)
                FROM kb_chunk_bindings b
                LEFT JOIN file_chunk_sets s ON s.chunk_set_id = b.chunk_set_id
                WHERE b.kb_id = ?
                  AND s.profile_id IS NOT NULL
                  AND b.chunk_set_id != (
                    SELECT s2.chunk_set_id
                    FROM file_chunk_sets s2
                    WHERE s2.file_url = b.file_url
                      AND s2.profile_id = s.profile_id
                    ORDER BY s2.updated_at DESC, s2.created_at DESC, s2.chunk_set_id DESC
                    LIMIT 1
                  )
                """,
                (kb_id,),
            ).fetchone()[0]
            or 0
        )
        kb_row = self._conn.execute(
            """
            SELECT embedding_provider, embedding_model, embedding_dimension, chunk_count, file_count, updated_at, index_dirty_at
            FROM rag_knowledge_bases
            WHERE kb_id = ?
            """,
            (kb_id,),
        ).fetchone()
        kb_provider = ""
        kb_model = ""
        kb_dimension = None
        kb_chunk_count = 0
        kb_file_count = 0
        kb_updated_at = None
        index_dirty_at = None
        if kb_row:
            kb_provider = (
                kb_row[0] or infer_embedding_provider(kb_row[1], fallback="openai") or "openai"
            )
            kb_model = kb_row[1] or ""
            kb_dimension = (
                kb_row[2] if kb_row[2] not in (None, "") else infer_embedding_dimension(kb_row[1])
            )
            kb_chunk_count = int((kb_row[3] or 0) or 0)
            kb_file_count = int((kb_row[4] or 0) or 0)
            kb_updated_at = kb_row[5]
            index_dirty_at = kb_row[6]

        if self._table_exists("rag_kb_files"):
            kb_file_count_row = self._conn.execute(
                "SELECT COUNT(*) FROM rag_kb_files WHERE kb_id = ?",
                (kb_id,),
            ).fetchone()
            kb_file_count = int((kb_file_count_row[0] if kb_file_count_row else 0) or kb_file_count)

            indexed_stats = self._conn.execute(
                """
                SELECT
                    SUM(CASE WHEN indexed_at IS NOT NULL AND indexed_at != '' THEN 1 ELSE 0 END),
                    MAX(indexed_at)
                FROM rag_kb_files
                WHERE kb_id = ?
                """,
                (kb_id,),
            ).fetchone()
            indexed_file_count = int((indexed_stats[0] or 0) if indexed_stats else 0)
            legacy_index_time = indexed_stats[1] if indexed_stats else None

            pending_file_count_row = self._conn.execute(
                """
                SELECT COUNT(*)
                FROM rag_kb_files kf
                LEFT JOIN catalog_items c ON c.file_url = kf.file_url
                WHERE kf.kb_id = ?
                  AND (
                    kf.indexed_at IS NULL
                    OR kf.indexed_at = ''
                    OR (
                        c.markdown_updated_at IS NOT NULL
                        AND c.markdown_updated_at > kf.indexed_at
                    )
                  )
                """,
                (kb_id,),
            ).fetchone()
            pending_file_count = int(
                (pending_file_count_row[0] if pending_file_count_row else 0) or 0
            )
        else:
            indexed_file_count = kb_file_count if kb_chunk_count > 0 else 0
            legacy_index_time = kb_updated_at
            pending_file_count = 0

        has_index = bool(latest)
        latest_index_time = (latest[6] or latest[7]) if latest else None
        if not has_index and (indexed_file_count > 0 or kb_chunk_count > 0):
            has_index = True
            latest_index_time = legacy_index_time or kb_updated_at

        effective_file_count = max(binding_file_count, kb_file_count)
        dirty_after_index = bool(
            index_dirty_at and (not latest_index_time or index_dirty_at > latest_index_time)
        )
        needs_reindex = bool(
            (
                effective_file_count > 0
                and (
                    pending_file_count > 0
                    or outdated_binding_count > 0
                    or not has_index
                    or (
                        latest_binding_at
                        and latest_index_time
                        and latest_binding_at > latest_index_time
                    )
                )
            )
            or (has_index and dirty_after_index)
        )
        latest_index_payload = None
        if latest:
            latest_index_payload = {
                "embedding_provider": latest[0]
                or infer_embedding_provider(latest[1], fallback="openai")
                or "openai",
                "embedding_model": latest[1],
                "embedding_dimension": (
                    latest[2]
                    if latest[2] not in (None, "")
                    else infer_embedding_dimension(latest[1])
                ),
                "index_type": latest[3],
                "status": latest[4],
                "chunk_count": latest[5] or 0,
                "built_at": latest[6] or latest[7],
            }
        elif has_index:
            latest_index_payload = {
                "embedding_provider": kb_provider or "openai",
                "embedding_model": kb_model,
                "embedding_dimension": kb_dimension,
                "index_type": "Flat",
                "status": "ready",
                "chunk_count": kb_chunk_count,
                "built_at": latest_index_time,
                "source": "legacy",
            }
        return {
            "kb_id": kb_id,
            "file_count": effective_file_count,
            "binding_file_count": binding_file_count,
            "kb_file_count": kb_file_count,
            "indexed_file_count": indexed_file_count,
            "pending_file_count": pending_file_count,
            "chunk_set_count": chunk_set_count,
            "has_index": has_index,
            "latest_binding_at": latest_binding_at,
            "index_dirty_at": index_dirty_at,
            "dirty_after_index": dirty_after_index,
            "binding_mode_counts": {
                "follow_latest": follow_latest_count,
                "pin": pin_count,
            },
            "outdated_binding_count": outdated_binding_count,
            "new_chunk_versions_available": outdated_binding_count > 0,
            "needs_reindex": needs_reindex,
            "latest_index": latest_index_payload,
        }

    def list_kb_chunk_bindings(self, kb_id: str) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            """
            SELECT
                b.kb_id,
                b.file_url,
                b.chunk_set_id,
                b.bound_at,
                b.bound_by,
                b.binding_mode,
                b.target_profile_id,
                s.profile_id,
                p.name AS profile_name,
                s.chunk_count,
                s.markdown_hash,
                s.updated_at AS chunk_set_updated_at,
                (
                    SELECT s2.chunk_set_id
                    FROM file_chunk_sets s2
                    WHERE s2.file_url = b.file_url
                      AND s2.profile_id = s.profile_id
                    ORDER BY s2.updated_at DESC, s2.created_at DESC, s2.chunk_set_id DESC
                    LIMIT 1
                ) AS latest_chunk_set_id
            FROM kb_chunk_bindings b
            LEFT JOIN file_chunk_sets s ON s.chunk_set_id = b.chunk_set_id
            LEFT JOIN chunk_profiles p ON p.profile_id = s.profile_id
            WHERE b.kb_id = ?
            ORDER BY b.bound_at DESC
            """,
            (kb_id,),
        )
        out: list[dict[str, Any]] = []
        for row in cur.fetchall():
            out.append(
                {
                    "kb_id": row[0],
                    "file_url": row[1],
                    "chunk_set_id": row[2],
                    "bound_at": row[3],
                    "bound_by": row[4],
                    "binding_mode": row[5] or "pin",
                    "target_profile_id": row[6] or "",
                    "profile_id": row[7],
                    "profile_name": row[8] or "",
                    "chunk_count": row[9] or 0,
                    "markdown_hash": row[10] or "",
                    "chunk_set_updated_at": row[11],
                    "latest_chunk_set_id": row[12] or "",
                    "is_latest_for_profile": (row[12] or "") == (row[2] or ""),
                }
            )
        return out

    def kb_committed_chunk_profiles(self, kb_id: str) -> list[dict[str, Any]]:
        """Return chunk profiles committed to a KB (bound chunk sets with chunk
        data), deduplicated by profile.

        Joins kb_chunk_bindings -> file_chunk_sets -> chunk_profiles. A profile
        only counts as "committed" when its bound chunk set actually holds chunk
        data (chunk_count > 0).
        """
        cur = self._conn.execute(
            """
            SELECT DISTINCT
                p.profile_id,
                p.name,
                p.chunk_size,
                p.chunk_overlap,
                p.splitter,
                p.tokenizer,
                p.version,
                p.config_hash,
                p.config_json
            FROM kb_chunk_bindings b
            JOIN file_chunk_sets s ON s.chunk_set_id = b.chunk_set_id
            JOIN chunk_profiles p ON p.profile_id = s.profile_id
            WHERE b.kb_id = ? AND s.chunk_count > 0
            """,
            (kb_id,),
        )
        out: list[dict[str, Any]] = []
        for row in cur.fetchall():
            out.append(
                {
                    "profile_id": row[0],
                    "name": row[1],
                    "chunk_size": row[2],
                    "chunk_overlap": row[3],
                    "splitter": row[4],
                    "tokenizer": row[5],
                    "version": row[6],
                    "config_hash": row[7],
                    "config_json": row[8],
                }
            )
        return out

    def upsert_agentic_ready_manifest(
        self,
        *,
        kb_id: str,
        profile: str,
        profile_version: str,
        status: str,
        output_dir: str = "",
        artifact_files: list[str] | None = None,
        doc_count: int = 0,
        section_count: int = 0,
        built_at: str | None = None,
        schema_versions: dict[str, Any] | None = None,
        error_message: str = "",
        publication_id: str = "",
        index_version_id: str | None = None,
        source_version_kind: str = "",
        source_version_id: str = "",
        artifact_digest: str = "",
    ) -> dict[str, Any]:
        """Create or replace the latest Agentic ready-data manifest registry row."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        normalized_status = str(status or "missing").strip().lower() or "missing"
        now = self._utcnow_iso()
        existing = self._conn.execute(
            """
            SELECT manifest_id, created_at
            FROM agentic_ready_manifests
            WHERE kb_id = ? AND profile = ?
            LIMIT 1
            """,
            (kb_id, normalized_profile),
        ).fetchone()
        manifest_id = existing[0] if existing else f"arm_{uuid.uuid4().hex}"
        created_at = existing[1] if existing else now
        artifact_files_json = json.dumps(artifact_files or [], ensure_ascii=False)
        schema_versions_json = json.dumps(schema_versions or {}, ensure_ascii=False, sort_keys=True)
        self._conn.execute(
            """
            INSERT INTO agentic_ready_manifests (
                manifest_id, kb_id, profile, profile_version, status, output_dir,
                artifact_files_json, doc_count, section_count, built_at, source_db,
                schema_versions_json, error_message, created_at, updated_at,
                publication_id, index_version_id, source_version_kind,
                source_version_id, artifact_digest
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(kb_id, profile) DO UPDATE SET
                profile_version = excluded.profile_version,
                status = excluded.status,
                output_dir = excluded.output_dir,
                artifact_files_json = excluded.artifact_files_json,
                doc_count = excluded.doc_count,
                section_count = excluded.section_count,
                built_at = excluded.built_at,
                schema_versions_json = excluded.schema_versions_json,
                error_message = excluded.error_message,
                publication_id = excluded.publication_id,
                index_version_id = excluded.index_version_id,
                source_version_kind = excluded.source_version_kind,
                source_version_id = excluded.source_version_id,
                artifact_digest = excluded.artifact_digest,
                updated_at = excluded.updated_at
            """,
            (
                manifest_id,
                kb_id,
                normalized_profile,
                str(profile_version or "1"),
                normalized_status,
                output_dir,
                artifact_files_json,
                int(doc_count or 0),
                int(section_count or 0),
                built_at,
                "postgresql",
                schema_versions_json,
                error_message,
                created_at,
                now,
                publication_id,
                index_version_id,
                source_version_kind,
                source_version_id,
                artifact_digest,
            ),
        )
        self._maybe_commit()
        return self.get_agentic_ready_manifest(kb_id=kb_id, profile=normalized_profile) or {}

    def get_agentic_ready_manifest(
        self, *, kb_id: str, profile: str = "general"
    ) -> dict[str, Any] | None:
        normalized_profile = str(profile or "general").strip().lower() or "general"
        row = self._conn.execute(
            """
            SELECT manifest_id, kb_id, profile, profile_version, status, output_dir,
                   artifact_files_json, doc_count, section_count, built_at, source_db,
                   schema_versions_json, error_message, created_at, updated_at,
                   publication_id, index_version_id, source_version_kind,
                   source_version_id, artifact_digest
            FROM agentic_ready_manifests
            WHERE kb_id = ? AND profile = ?
            LIMIT 1
            """,
            (kb_id, normalized_profile),
        ).fetchone()
        if not row:
            return None
        return self._agentic_manifest_row_to_dict(row)

    def _agentic_manifest_row_to_dict(self, row: Any) -> dict[str, Any]:
        try:
            artifact_files = json.loads(row[6] or "[]")
        except Exception:
            artifact_files = []
        try:
            schema_versions = json.loads(row[11] or "{}")
        except Exception:
            schema_versions = {}
        return {
            "manifest_id": row[0],
            "kb_id": row[1],
            "profile": row[2],
            "profile_version": row[3],
            "status": row[4],
            "output_dir": row[5] or "",
            "artifact_files": artifact_files if isinstance(artifact_files, list) else [],
            "doc_count": row[7] or 0,
            "section_count": row[8] or 0,
            "built_at": row[9],
            "source_db": "postgresql",
            "schema_versions": schema_versions if isinstance(schema_versions, dict) else {},
            "error_message": row[12] or "",
            "created_at": row[13],
            "updated_at": row[14],
            "publication_id": row[15] or "",
            "index_version_id": row[16],
            "source_version_kind": row[17] or "",
            "source_version_id": row[18] or "",
            "artifact_digest": row[19] or "",
        }

    @staticmethod
    def _agentic_ready_path_keys(value: str | None) -> set[str]:
        raw = str(value or "").strip()
        if not raw:
            return set()
        absolute = Path(os.path.abspath(raw))
        keys = {os.path.normcase(os.path.normpath(str(absolute)))}
        try:
            keys.add(os.path.normcase(os.path.normpath(str(absolute.resolve(strict=False)))))
        except OSError:
            pass
        return keys

    @staticmethod
    def _agentic_ready_path_key_sets_overlap(
        left_keys: set[str],
        right_keys: set[str],
    ) -> bool:
        for left in left_keys:
            for right in right_keys:
                try:
                    common = os.path.commonpath((left, right))
                except ValueError:
                    continue
                if common in {left, right}:
                    return True
        return False

    def _agentic_ready_paths_conflict(
        self,
        publication_id: str,
        *paths: str,
        include_manifests: bool = True,
    ) -> bool:
        candidate_keys: set[str] = set()
        for path in paths:
            candidate_keys.update(self._agentic_ready_path_keys(path))
        if not candidate_keys:
            return False
        rows = self._conn.execute(
            """
            SELECT publication.publication_id, publication.output_dir
            FROM agentic_ready_publications AS publication
            LEFT JOIN agentic_ready_publication_gc AS gc
              ON gc.publication_id = publication.publication_id
            WHERE publication.publication_id <> ?
              AND publication.output_dir <> ''
              AND COALESCE(gc.state, '') <> 'deleted'
            """,
            (publication_id,),
        ).fetchall()
        if include_manifests:
            rows.extend(
                self._conn.execute(
                    """
                    SELECT COALESCE(publication_id, ''), output_dir
                    FROM agentic_ready_manifests
                    WHERE COALESCE(publication_id, '') <> ? AND output_dir <> ''
                    """,
                    (publication_id,),
                ).fetchall()
            )
        rows.extend(
            self._conn.execute(
                """
                SELECT publication_id, quarantine_dir
                FROM agentic_ready_publication_gc
                WHERE publication_id <> ?
                  AND quarantine_dir IS NOT NULL AND quarantine_dir <> ''
                  AND state IN ('claimed', 'delete_failed')
                """,
                (publication_id,),
            ).fetchall()
        )
        return any(
            self._agentic_ready_path_key_sets_overlap(
                candidate_keys,
                self._agentic_ready_path_keys(str(row[1] or "")),
            )
            for row in rows
        )

    def record_agentic_ready_publication(
        self,
        *,
        kb_id: str,
        index_version_id: str | None,
        source_version_kind: str,
        source_version_id: str,
        profile: str,
        profile_version: str,
        status: str,
        output_dir: str,
        artifact_digest: str,
        artifact_files: list[str] | None = None,
        doc_count: int = 0,
        section_count: int = 0,
        built_at: str | None = None,
        schema_versions: dict[str, Any] | None = None,
        smoke_result: dict[str, Any] | None = None,
        error_message: str = "",
    ) -> dict[str, Any]:
        """Persist one independent validated or failed ready-data build attempt."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        normalized_status = str(status or "failed").strip().lower() or "failed"
        if normalized_status not in {"failed", "validated"}:
            raise ValueError("publication status must be 'failed' or 'validated'")
        normalized_index_version_id = str(index_version_id).strip() if index_version_id else None
        normalized_source_kind = str(source_version_kind or "").strip().lower()
        normalized_source_id = str(source_version_id or "").strip()
        if not normalized_source_kind or not normalized_source_id:
            raise ValueError("source_version_kind and source_version_id are required")
        normalized_digest = str(artifact_digest or "").strip()
        if not normalized_digest:
            raise ValueError("artifact_digest is required")
        normalized_smoke_result = self._bounded_agentic_ready_smoke_result(smoke_result)

        now = self._utcnow_iso()
        publication_id = f"arp_{uuid.uuid4().hex}"
        with self.transaction():
            self._conn.execute(
                "UPDATE rag_knowledge_bases SET kb_id = kb_id WHERE kb_id = ?",
                (kb_id,),
            )
            if normalized_status == "validated" and self._agentic_ready_paths_conflict(
                publication_id,
                str(output_dir or ""),
                include_manifests=not normalized_source_kind.startswith("legacy"),
            ):
                raise ValueError("ready-data publication output path is already reserved")
            self._conn.execute(
                """
                INSERT INTO agentic_ready_publications (
                    publication_id, kb_id, index_version_id, source_version_kind,
                    source_version_id, profile, profile_version, status, output_dir,
                    artifact_files_json, doc_count, section_count, built_at,
                    artifact_digest, source_db, schema_versions_json, smoke_result_json,
                    error_message, validated_at, published_at, attempt_disposition,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '', ?, ?)
                """,
                (
                    publication_id,
                    kb_id,
                    normalized_index_version_id,
                    normalized_source_kind,
                    normalized_source_id,
                    normalized_profile,
                    str(profile_version or "1"),
                    normalized_status,
                    str(output_dir or ""),
                    json.dumps(artifact_files or [], ensure_ascii=False),
                    int(doc_count or 0),
                    int(section_count or 0),
                    built_at,
                    normalized_digest,
                    "postgresql",
                    json.dumps(schema_versions or {}, ensure_ascii=False, sort_keys=True),
                    json.dumps(normalized_smoke_result, ensure_ascii=False, sort_keys=True),
                    error_message,
                    now if normalized_status == "validated" else None,
                    now,
                    now,
                ),
            )
        return self.get_agentic_ready_publication(publication_id) or {}

    @staticmethod
    def _bounded_agentic_ready_smoke_result(
        value: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {}

        def text(key: str, limit: int) -> str:
            return " ".join(str(value.get(key) or "").split())[:limit].rstrip()

        def integer(key: str, *, maximum: int) -> int:
            try:
                parsed = int(value.get(key) or 0)
            except (TypeError, ValueError, OverflowError):
                return 0
            return max(0, min(parsed, maximum))

        result = {
            "contract_version": text("contract_version", 64),
            "status": text("status", 32),
            "checked_at": text("checked_at", 64),
            "elapsed_ms": integer("elapsed_ms", maximum=86_400_000),
            "query_source": text("query_source", 32),
            "query": text("query", 160),
            "query_sha256": text("query_sha256", 64),
            "matched_doc_id": text("matched_doc_id", 512),
            "matched_file_url": text("matched_file_url", 512),
            "failure_reason": text("failure_reason", 160),
            "catalog_doc_count": integer(
                "catalog_doc_count",
                maximum=2_147_483_647,
            ),
        }
        return result

    def discard_agentic_ready_publication(
        self,
        publication_id: str,
        *,
        expected_active_publication_id: str,
    ) -> bool:
        """Remove an unserved validated duplicate before its staging directory is cleaned."""
        with self.transaction():
            result = self._conn.execute(
                """
                DELETE FROM agentic_ready_publications
                WHERE publication_id = ?
                  AND status = 'validated'
                  AND COALESCE(attempt_disposition, '') = ''
                  AND NOT EXISTS (
                      SELECT 1
                      FROM agentic_ready_slots
                      WHERE active_publication_id = ? OR previous_publication_id = ?
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM agentic_ready_publication_gc
                      WHERE publication_id = agentic_ready_publications.publication_id
                  )
                  AND EXISTS (
                      SELECT 1
                      FROM agentic_ready_slots
                      WHERE kb_id = agentic_ready_publications.kb_id
                        AND profile = agentic_ready_publications.profile
                        AND active_publication_id = ?
                  )
                """,
                (
                    publication_id,
                    publication_id,
                    publication_id,
                    expected_active_publication_id,
                ),
            )
        return result.rowcount == 1

    def mark_agentic_ready_publication_redundant_duplicate(
        self,
        publication_id: str,
        *,
        expected_active_publication_id: str,
    ) -> bool:
        """Classify one validated same-identity attempt for governed retention."""
        now = self._utcnow_iso()
        with self.transaction():
            candidate_lock = self._conn.execute(
                "UPDATE agentic_ready_publications SET updated_at = updated_at WHERE publication_id = ?",
                (publication_id,),
            )
            if candidate_lock.rowcount != 1:
                return False
            candidate = self.get_agentic_ready_publication(publication_id)
            active = self.get_agentic_ready_publication(expected_active_publication_id)
            if (
                not candidate
                or not active
                or candidate["status"] != "validated"
                or bool(candidate["attempt_disposition"])
                or active["status"] != "active"
                or any(
                    candidate[field] != active[field]
                    for field in (
                        "kb_id",
                        "profile",
                        "source_version_kind",
                        "source_version_id",
                        "artifact_digest",
                    )
                )
                or self._agentic_ready_paths_conflict(
                    publication_id,
                    str(candidate["output_dir"]),
                )
            ):
                return False
            slot = self._conn.execute(
                """
                SELECT active_publication_id, previous_publication_id
                FROM agentic_ready_slots
                WHERE kb_id = ? AND profile = ?
                LIMIT 1
                """,
                (candidate["kb_id"], candidate["profile"]),
            ).fetchone()
            if (
                not slot
                or slot[0] != expected_active_publication_id
                or publication_id in {slot[0], slot[1]}
            ):
                return False
            existing = self._conn.execute(
                """
                SELECT retention_class, state
                FROM agentic_ready_publication_gc
                WHERE publication_id = ?
                """,
                (publication_id,),
            ).fetchone()
            if existing:
                return tuple(existing) == ("redundant_duplicate", "eligible")
            self._conn.execute(
                """
                INSERT INTO agentic_ready_publication_gc (
                    publication_id, retention_class, state, marked_at,
                    claim_token, quarantine_dir, claimed_at, lease_expires_at, deleted_at,
                    last_error, updated_at
                )
                VALUES (?, 'redundant_duplicate', 'eligible', ?, NULL, NULL, NULL, NULL, NULL, '', ?)
                """,
                (publication_id, now, now),
            )
        return True

    def mark_agentic_ready_publication_superseded_generation(
        self,
        publication_id: str,
    ) -> bool:
        """Reserve a non-serving validated attempt for future superseded retention."""
        now = self._utcnow_iso()
        with self.transaction(immediate=True):
            current = self.get_agentic_ready_publication(publication_id)
            if (
                not current
                or current["status"] != "validated"
                or current["attempt_disposition"] not in {"", "superseded_generation"}
                or self._conn.execute(
                    """
                    SELECT 1 FROM agentic_ready_slots
                    WHERE active_publication_id = ? OR previous_publication_id = ?
                    LIMIT 1
                    """,
                    (publication_id, publication_id),
                ).fetchone()
                or self._conn.execute(
                    """
                    SELECT 1 FROM agentic_ready_manifests
                    WHERE publication_id = ?
                    LIMIT 1
                    """,
                    (publication_id,),
                ).fetchone()
            ):
                return False
            if current["retention_class"]:
                if (
                    current["retention_class"] != "redundant_duplicate"
                    or current["gc_state"] != "eligible"
                ):
                    return False
                self._conn.execute(
                    "DELETE FROM agentic_ready_publication_gc WHERE publication_id = ?",
                    (publication_id,),
                )
            elif current["attempt_disposition"] == "superseded_generation":
                return True
            result = self._conn.execute(
                """
                UPDATE agentic_ready_publications
                SET attempt_disposition = 'superseded_generation', updated_at = ?
                WHERE publication_id = ?
                  AND status = 'validated'
                  AND attempt_disposition IN ('', 'superseded_generation')
                """,
                (now, publication_id),
            )
            if result.rowcount != 1:
                raise RuntimeError("ready-data superseded-generation disposition lost its guard")
        return True

    def _agentic_ready_publication_columns(self) -> frozenset[str]:
        cached = self._agentic_ready_publication_columns_cache
        if cached is None:
            cached = frozenset(self._conn.table_columns("agentic_ready_publications"))
            self._agentic_ready_publication_columns_cache = cached
        return cached

    def get_agentic_ready_publication(self, publication_id: str) -> dict[str, Any] | None:
        publication_columns = self._agentic_ready_publication_columns()
        attempt_disposition_sql = (
            "p.attempt_disposition" if "attempt_disposition" in publication_columns else "''"
        )
        smoke_result_sql = (
            "p.smoke_result_json" if "smoke_result_json" in publication_columns else "'{}'"
        )
        row = self._conn.execute(
            f"""
            SELECT p.publication_id, p.kb_id, p.index_version_id, p.profile,
                   p.profile_version, p.source_version_kind, p.source_version_id,
                   p.status, p.output_dir, p.artifact_files_json, p.doc_count,
                   p.section_count, p.built_at, p.artifact_digest, p.source_db,
                   p.schema_versions_json, p.error_message, p.validated_at,
                   p.published_at, {attempt_disposition_sql}, p.created_at, p.updated_at,
                   g.retention_class, g.state, g.marked_at, g.claim_token,
                   g.quarantine_dir, g.claimed_at, g.lease_expires_at,
                   g.deleted_at, g.last_error,
                   g.updated_at, {smoke_result_sql}
            FROM agentic_ready_publications p
            LEFT JOIN agentic_ready_publication_gc g
              ON g.publication_id = p.publication_id
            WHERE p.publication_id = ?
            LIMIT 1
            """,
            (publication_id,),
        ).fetchone()
        if not row:
            return None
        try:
            artifact_files = json.loads(row[9] or "[]")
        except Exception:
            artifact_files = []
        try:
            schema_versions = json.loads(row[15] or "{}")
        except Exception:
            schema_versions = {}
        try:
            smoke_result = json.loads(row[32] or "{}")
        except Exception:
            smoke_result = {}
        return {
            "publication_id": row[0],
            "kb_id": row[1],
            "index_version_id": row[2],
            "source_version_kind": row[5],
            "source_version_id": row[6],
            "profile": row[3],
            "profile_version": row[4],
            "status": row[7],
            "output_dir": row[8] or "",
            "artifact_files": artifact_files if isinstance(artifact_files, list) else [],
            "doc_count": row[10] or 0,
            "section_count": row[11] or 0,
            "built_at": row[12],
            "artifact_digest": row[13] or "",
            "source_db": "postgresql",
            "schema_versions": schema_versions if isinstance(schema_versions, dict) else {},
            "smoke_result": smoke_result if isinstance(smoke_result, dict) else {},
            "error_message": row[16] or "",
            "validated_at": row[17],
            "published_at": row[18],
            "attempt_disposition": row[19] or "",
            "created_at": row[20],
            "updated_at": row[21],
            "retention_class": row[22] or "",
            "gc_state": row[23] or "",
            "gc_marked_at": row[24],
            "gc_claim_token": row[25] or "",
            "gc_quarantine_dir": row[26] or "",
            "gc_claimed_at": row[27],
            "gc_lease_expires_at": row[28],
            "gc_deleted_at": row[29],
            "gc_last_error": row[30] or "",
            "gc_updated_at": row[31],
        }

    def list_agentic_ready_publications_for_gc(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("""
            SELECT publication_id
            FROM agentic_ready_publications
            ORDER BY kb_id, profile, publication_id
            """).fetchall()
        return [
            publication
            for row in rows
            if (publication := self.get_agentic_ready_publication(str(row[0]))) is not None
        ]

    def list_agentic_ready_slots_for_gc(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("""
            SELECT kb_id, profile, active_publication_id, previous_publication_id, updated_at
            FROM agentic_ready_slots
            ORDER BY kb_id, profile
            """).fetchall()
        return [
            {
                "kb_id": row[0],
                "profile": row[1],
                "active_publication_id": row[2],
                "previous_publication_id": row[3],
                "updated_at": row[4],
            }
            for row in rows
        ]

    def claim_agentic_ready_publication_gc(
        self,
        publication_id: str,
        *,
        expected_gc_state: str,
        expected_marked_at: str,
        quarantine_dir: str,
        cutoff_at: str | None = None,
        minimum_age_days: int = 14,
        keep_latest: int = 2,
        claim_lease_seconds: int = 300,
        expected_claim_token: str = "",
    ) -> dict[str, Any] | None:
        """CAS-claim a non-serving redundant attempt before filesystem mutation."""
        normalized_state = str(expected_gc_state or "").strip().lower()
        if normalized_state not in {"eligible", "claimed", "delete_failed"}:
            return None
        now = self._utcnow_iso()
        now_dt = self._parse_iso_to_utc(now)
        cutoff_dt = self._parse_iso_to_utc(cutoff_at) if cutoff_at else now_dt
        if now_dt is None or cutoff_dt is None:
            raise ValueError("ready-data GC claim timestamps are invalid")
        if minimum_age_days < 0 or keep_latest < 0 or claim_lease_seconds <= 0:
            raise ValueError("ready-data GC claim policy is invalid")
        lease_expires_at = (now_dt + timedelta(seconds=claim_lease_seconds)).isoformat()
        with self.transaction():
            publication_lock = self._conn.execute(
                "UPDATE agentic_ready_publications SET updated_at = updated_at WHERE publication_id = ?",
                (publication_id,),
            )
            if publication_lock.rowcount != 1:
                return None
            current = self.get_agentic_ready_publication(publication_id)
            if (
                not current
                or current["status"] != "validated"
                or bool(current["attempt_disposition"])
                or current["retention_class"] != "redundant_duplicate"
                or current["gc_state"] != normalized_state
                or current["gc_marked_at"] != expected_marked_at
                or self._agentic_ready_paths_conflict(
                    publication_id,
                    str(current["output_dir"]),
                    quarantine_dir,
                )
                or self._conn.execute(
                    """
                    SELECT 1 FROM agentic_ready_slots
                    WHERE active_publication_id = ? OR previous_publication_id = ?
                    LIMIT 1
                    """,
                    (publication_id, publication_id),
                ).fetchone()
                or self._conn.execute(
                    """
                    SELECT 1 FROM agentic_ready_manifests
                    WHERE publication_id = ?
                    LIMIT 1
                    """,
                    (publication_id,),
                ).fetchone()
            ):
                return None
            if normalized_state == "claimed":
                current_lease = self._parse_iso_to_utc(current["gc_lease_expires_at"])
                if (
                    current["gc_quarantine_dir"] != quarantine_dir
                    or current["gc_claim_token"] != expected_claim_token
                    or current_lease is None
                    or current_lease > cutoff_dt
                ):
                    return None
            elif normalized_state == "eligible":
                marked_at = self._parse_iso_to_utc(current["gc_marked_at"])
                if marked_at is None or marked_at > cutoff_dt - timedelta(days=minimum_age_days):
                    return None
                cohort = self._conn.execute(
                    """
                    SELECT p.publication_id, g.marked_at
                    FROM agentic_ready_publications p
                    JOIN agentic_ready_publication_gc g
                      ON g.publication_id = p.publication_id
                    WHERE p.kb_id = ? AND p.profile = ?
                      AND p.status = 'validated'
                      AND COALESCE(p.attempt_disposition, '') = ''
                      AND g.retention_class = 'redundant_duplicate'
                      AND g.state IN ('eligible', 'claimed', 'delete_failed')
                    """,
                    (current["kb_id"], current["profile"]),
                ).fetchall()
                ranked: list[tuple[datetime, str]] = []
                for cohort_id, cohort_marked_at in cohort:
                    parsed = self._parse_iso_to_utc(cohort_marked_at)
                    if parsed is not None:
                        ranked.append((parsed, str(cohort_id)))
                ranked.sort(reverse=True)
                if publication_id in {item[1] for item in ranked[:keep_latest]}:
                    return None
            claim_token = f"argc_{uuid.uuid4().hex}"
            result = self._conn.execute(
                """
                UPDATE agentic_ready_publication_gc
                SET state = 'claimed', claim_token = ?, quarantine_dir = ?,
                    claimed_at = ?, lease_expires_at = ?, last_error = '', updated_at = ?
                WHERE publication_id = ?
                  AND retention_class = 'redundant_duplicate'
                  AND state = ?
                  AND marked_at = ?
                """,
                (
                    claim_token,
                    quarantine_dir,
                    now,
                    lease_expires_at,
                    now,
                    publication_id,
                    normalized_state,
                    expected_marked_at,
                ),
            )
            if result.rowcount != 1:
                return None
        return self.get_agentic_ready_publication(publication_id)

    def finish_agentic_ready_publication_gc(
        self,
        publication_id: str,
        *,
        claim_token: str,
        deleted: bool,
        error_message: str = "",
    ) -> dict[str, Any] | None:
        """Finalize a claimed attempt as an audit tombstone or retryable failure."""
        now = self._utcnow_iso()
        with self.transaction():
            current = self.get_agentic_ready_publication(publication_id)
            if (
                not current
                or current["status"] != "validated"
                or bool(current["attempt_disposition"])
                or current["gc_state"] != "claimed"
                or current["gc_claim_token"] != claim_token
                or self._agentic_ready_paths_conflict(
                    publication_id,
                    str(current["output_dir"]),
                    str(current["gc_quarantine_dir"]),
                )
                or self._conn.execute(
                    """
                    SELECT 1 FROM agentic_ready_slots
                    WHERE active_publication_id = ? OR previous_publication_id = ?
                    LIMIT 1
                    """,
                    (publication_id, publication_id),
                ).fetchone()
                or self._conn.execute(
                    """
                    SELECT 1 FROM agentic_ready_manifests
                    WHERE publication_id = ?
                    LIMIT 1
                    """,
                    (publication_id,),
                ).fetchone()
            ):
                return None
            if deleted:
                publication_result = self._conn.execute(
                    """
                    UPDATE agentic_ready_publications
                    SET output_dir = '', artifact_files_json = '[]', updated_at = ?
                    WHERE publication_id = ? AND status = 'validated'
                    """,
                    (now, publication_id),
                )
                gc_result = self._conn.execute(
                    """
                    UPDATE agentic_ready_publication_gc
                    SET state = 'deleted', deleted_at = ?, lease_expires_at = NULL,
                        last_error = '', updated_at = ?
                    WHERE publication_id = ? AND state = 'claimed' AND claim_token = ?
                    """,
                    (now, now, publication_id, claim_token),
                )
                if publication_result.rowcount != 1 or gc_result.rowcount != 1:
                    raise RuntimeError("ready-data GC tombstone finalization lost its claim")
            else:
                result = self._conn.execute(
                    """
                    UPDATE agentic_ready_publication_gc
                    SET state = 'delete_failed', lease_expires_at = NULL,
                        last_error = ?, updated_at = ?
                    WHERE publication_id = ? AND state = 'claimed' AND claim_token = ?
                    """,
                    (
                        str(error_message or "ready_data deletion failed"),
                        now,
                        publication_id,
                        claim_token,
                    ),
                )
                if result.rowcount != 1:
                    raise RuntimeError("ready-data GC failure finalization lost its claim")
        return self.get_agentic_ready_publication(publication_id)

    @staticmethod
    def _agentic_ready_severity_max(*values: str) -> str:
        rank = {"none": 0, "soft_stale": 1, "hard_stale": 2}
        return max(
            (str(value or "none") for value in values),
            key=lambda value: rank.get(value, -1),
        )

    @staticmethod
    def _agentic_ready_json_list(value: str | None) -> list[str]:
        try:
            parsed = json.loads(value or "[]")
        except (TypeError, ValueError):
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item) for item in parsed if str(item or "").strip()]

    def set_agentic_ready_automation(
        self,
        *,
        kb_id: str,
        profile: str = "general",
        automatic_build_enabled: bool,
        automatic_publish_enabled: bool,
    ) -> dict[str, Any]:
        """Persist a valid default-off automation combination without launching work."""
        if automatic_publish_enabled and not automatic_build_enabled:
            raise ValueError("automatic publish requires automatic build")
        normalized_profile = str(profile or "general").strip().lower() or "general"
        now = self._utcnow_iso()
        with self.transaction(immediate=True):
            kb_exists = self._conn.execute(
                "SELECT 1 FROM rag_knowledge_bases WHERE kb_id = ? LIMIT 1",
                (kb_id,),
            ).fetchone()
            if not kb_exists:
                raise ValueError("knowledge base not found")
            self._conn.execute(
                """
                INSERT INTO agentic_ready_slots (
                    kb_id, profile, active_publication_id, previous_publication_id,
                    automatic_build_enabled, automatic_publish_enabled, updated_at
                )
                VALUES (?, ?, NULL, NULL, ?, ?, ?)
                ON CONFLICT(kb_id, profile) DO UPDATE SET
                    automatic_build_enabled = excluded.automatic_build_enabled,
                    automatic_publish_enabled = excluded.automatic_publish_enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    kb_id,
                    normalized_profile,
                    int(bool(automatic_build_enabled)),
                    int(bool(automatic_publish_enabled)),
                    now,
                ),
            )
        return self.get_agentic_ready_publication_state(
            kb_id=kb_id,
            profile=normalized_profile,
        )

    def record_agentic_ready_manual_publication_state(
        self,
        *,
        kb_id: str,
        profile: str,
        publication_id: str,
        published: bool,
    ) -> None:
        """Expose one explicit build candidate without changing automation settings."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        now = self._utcnow_iso()
        with self.transaction(immediate=True):
            publication = self.get_agentic_ready_publication(publication_id)
            expected_status = "active" if published else "validated"
            if (
                not publication
                or str(publication.get("kb_id") or "") != kb_id
                or str(publication.get("profile") or "") != normalized_profile
                or str(publication.get("status") or "") != expected_status
                or bool(publication.get("attempt_disposition"))
            ):
                raise ValueError("ready-data manual publication state is invalid")
            self._conn.execute(
                """
                INSERT INTO agentic_ready_slots (
                    kb_id, profile, active_publication_id, previous_publication_id,
                    automatic_build_enabled, automatic_publish_enabled, updated_at
                )
                VALUES (?, ?, NULL, NULL, 0, 0, ?)
                ON CONFLICT(kb_id, profile) DO NOTHING
                """,
                (kb_id, normalized_profile, now),
            )
            if published:
                active = self.get_agentic_ready_publication_state(
                    kb_id=kb_id,
                    profile=normalized_profile,
                )
                if active.get("active_publication_id") != publication_id:
                    raise ValueError("ready-data manual publication is not active")
            generation_row = self._conn.execute(
                """
                SELECT event_generation
                FROM agentic_ready_source_state
                WHERE kb_id = ? AND profile = ?
                """,
                (kb_id, normalized_profile),
            ).fetchone()
            generation = int(generation_row[0] or 0) if generation_row else 0
            prior = self._conn.execute(
                """
                SELECT automation_state, last_attempted_generation,
                       last_attempt_publication_id
                FROM agentic_ready_automation
                WHERE kb_id = ? AND profile = ?
                """,
                (kb_id, normalized_profile),
            ).fetchone()
            if (
                not published
                and prior
                and str(prior[0] or "") == "awaiting_publish"
                and prior[2]
                and str(prior[2]) != publication_id
                and int(prior[1] or 0) < generation
            ):
                self.mark_agentic_ready_publication_superseded_generation(str(prior[2]))
            automation_state = "succeeded" if published else "awaiting_publish"
            self._conn.execute(
                """
                INSERT INTO agentic_ready_automation (
                    kb_id, profile, automation_state, running_generation,
                    last_attempted_generation, claim_token, claimed_at,
                    lease_expires_at, last_attempt_publication_id,
                    last_success_at, last_error, updated_at
                )
                VALUES (?, ?, ?, NULL, ?, NULL, NULL, NULL, ?, ?, '', ?)
                ON CONFLICT(kb_id, profile) DO UPDATE SET
                    automation_state = excluded.automation_state,
                    running_generation = NULL,
                    last_attempted_generation = excluded.last_attempted_generation,
                    claim_token = NULL,
                    claimed_at = NULL,
                    lease_expires_at = NULL,
                    last_attempt_publication_id = excluded.last_attempt_publication_id,
                    last_success_at = CASE
                        WHEN excluded.automation_state = 'succeeded'
                        THEN excluded.last_success_at
                        ELSE agentic_ready_automation.last_success_at
                    END,
                    last_error = '',
                    updated_at = excluded.updated_at
                """,
                (
                    kb_id,
                    normalized_profile,
                    automation_state,
                    generation,
                    publication_id,
                    now if published else None,
                    now,
                ),
            )

    def record_agentic_ready_manual_operation(
        self,
        *,
        kb_id: str,
        profile: str,
        operation_kind: str,
        operation_state: str,
    ) -> None:
        """Persist manual-operation evidence without replacing automation work."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        normalized_kind = str(operation_kind or "").strip().lower()
        normalized_state = str(operation_state or "").strip().lower()
        if normalized_kind not in {"publish", "rollback"}:
            raise ValueError("invalid ready-data manual operation kind")
        if normalized_state not in {"succeeded", "failed"}:
            raise ValueError("invalid ready-data manual operation state")
        now = self._utcnow_iso()
        with self.transaction(immediate=True):
            self._conn.execute(
                """
                INSERT INTO agentic_ready_manual_operation_state (
                    kb_id, profile, operation_kind, operation_state, operation_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(kb_id, profile) DO UPDATE SET
                    operation_kind = excluded.operation_kind,
                    operation_state = excluded.operation_state,
                    operation_at = excluded.operation_at
                """,
                (
                    kb_id,
                    normalized_profile,
                    normalized_kind,
                    normalized_state,
                    now,
                ),
            )

    def get_agentic_ready_manual_operation(
        self,
        *,
        kb_id: str,
        profile: str,
    ) -> dict[str, str] | None:
        if not self._table_exists("agentic_ready_manual_operation_state"):
            return None
        normalized_profile = str(profile or "general").strip().lower() or "general"
        row = self._conn.execute(
            """
            SELECT operation_kind, operation_state, operation_at
            FROM agentic_ready_manual_operation_state
            WHERE kb_id = ? AND profile = ?
            LIMIT 1
            """,
            (kb_id, normalized_profile),
        ).fetchone()
        if not row:
            return None
        return {
            "kind": str(row[0]),
            "state": str(row[1]),
            "operation_at": str(row[2]),
        }

    @staticmethod
    def _agentic_ready_automation_timestamp(now: datetime | None = None) -> str:
        value = now or datetime.now(timezone.utc)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()

    def get_agentic_ready_automation_state(
        self,
        *,
        kb_id: str,
        profile: str = "general",
        include_claim_token: bool = False,
    ) -> dict[str, Any]:
        normalized_profile = str(profile or "general").strip().lower() or "general"
        row = self._conn.execute(
            """
            SELECT a.automation_state, a.running_generation,
                   a.last_attempted_generation, a.claim_token,
                   a.claimed_at, a.lease_expires_at,
                   a.last_attempt_publication_id, a.last_success_at,
                   a.last_error, a.updated_at,
                   s.automatic_build_enabled, s.automatic_publish_enabled,
                   ss.event_generation, ss.pending_evaluation_generation,
                   ss.evaluated_generation
            FROM agentic_ready_slots AS s
            LEFT JOIN agentic_ready_automation AS a
              ON a.kb_id = s.kb_id AND a.profile = s.profile
            LEFT JOIN agentic_ready_source_state AS ss
              ON ss.kb_id = s.kb_id AND ss.profile = s.profile
            WHERE s.kb_id = ? AND s.profile = ?
            LIMIT 1
            """,
            (kb_id, normalized_profile),
        ).fetchone()
        if not row:
            return {
                "kb_id": kb_id,
                "profile": normalized_profile,
                "automation_state": "disabled",
                "running_generation": None,
                "last_attempted_generation": 0,
                "claim_token": None,
                "claimed_at": None,
                "lease_expires_at": None,
                "last_attempt_publication_id": None,
                "last_success_at": None,
                "last_error": "",
                "updated_at": None,
                "automatic_build_enabled": False,
                "automatic_publish_enabled": False,
                "event_generation": 0,
                "pending_evaluation_generation": None,
                "evaluated_generation": 0,
            }
        build_enabled = bool(row[10])
        pending_generation = int(row[13]) if row[13] is not None else None
        running_generation = int(row[1]) if row[1] is not None else None
        stored_state = str(row[0] or "")
        if stored_state == "pending" and pending_generation is None and running_generation is None:
            automation_state = "succeeded"
        elif stored_state:
            automation_state = stored_state
        elif not build_enabled:
            automation_state = "disabled"
        elif pending_generation is not None:
            automation_state = "pending"
        else:
            automation_state = "idle"
        return {
            "kb_id": kb_id,
            "profile": normalized_profile,
            "automation_state": automation_state,
            "running_generation": running_generation,
            "last_attempted_generation": int(row[2] or 0),
            "claim_token": str(row[3]) if include_claim_token and row[3] else None,
            "claimed_at": row[4],
            "lease_expires_at": row[5],
            "last_attempt_publication_id": str(row[6]) if row[6] else None,
            "last_success_at": row[7],
            "last_error": str(row[8] or ""),
            "updated_at": row[9],
            "automatic_build_enabled": build_enabled,
            "automatic_publish_enabled": bool(row[11]),
            "event_generation": int(row[12] or 0),
            "pending_evaluation_generation": pending_generation,
            "evaluated_generation": int(row[14] or 0),
        }

    def _select_agentic_ready_automation_candidate(
        self,
        *,
        now_iso: str,
    ) -> sqlite3.Row | tuple[Any, ...] | None:
        return self._conn.execute(
            """
            SELECT s.kb_id, s.profile, ss.pending_evaluation_generation,
                   s.automatic_publish_enabled,
                   a.automation_state, a.running_generation,
                   a.last_attempted_generation, a.lease_expires_at,
                   a.last_attempt_publication_id,
                   p.status, p.attempt_disposition,
                   g.state, s.active_publication_id
            FROM agentic_ready_slots AS s
            JOIN rag_knowledge_bases AS kb ON kb.kb_id = s.kb_id
            JOIN agentic_ready_source_state AS ss
              ON ss.kb_id = s.kb_id AND ss.profile = s.profile
            LEFT JOIN agentic_ready_automation AS a
              ON a.kb_id = s.kb_id AND a.profile = s.profile
            LEFT JOIN agentic_ready_publications AS p
              ON p.publication_id = a.last_attempt_publication_id
            LEFT JOIN agentic_ready_publication_gc AS g
              ON g.publication_id = p.publication_id
            WHERE s.automatic_build_enabled = 1
              AND ss.pending_evaluation_generation IS NOT NULL
              AND ss.pending_evaluation_generation = ss.event_generation
              AND ss.pending_evaluation_generation > ss.evaluated_generation
              AND (
                    a.kb_id IS NULL
                    OR (
                        (
                            a.automation_state != 'running'
                            OR a.lease_expires_at IS NULL
                            OR a.lease_expires_at <= ?
                        )
                        AND (
                            ss.pending_evaluation_generation
                                > COALESCE(a.last_attempted_generation, 0)
                            OR (
                                a.automation_state = 'running'
                                AND a.running_generation = ss.pending_evaluation_generation
                                AND (
                                    a.lease_expires_at IS NULL
                                    OR a.lease_expires_at <= ?
                                )
                            )
                            OR (
                                a.automation_state = 'awaiting_publish'
                                AND a.last_attempted_generation
                                    = ss.pending_evaluation_generation
                                AND s.automatic_publish_enabled = 1
                                AND p.status = 'validated'
                                AND ai_json_extract(
                                    CASE WHEN ai_json_valid(p.smoke_result_json)
                                        THEN p.smoke_result_json ELSE '{}'
                                    END,
                                    '$.contract_version'
                                ) = 'ready-data-staging-smoke.v1'
                                AND (
                                    (
                                        ai_json_extract(
                                            CASE WHEN ai_json_valid(p.smoke_result_json)
                                                THEN p.smoke_result_json ELSE '{}'
                                            END,
                                            '$.status'
                                        ) = 'passed'
                                        AND CAST(ai_json_extract(
                                            CASE WHEN ai_json_valid(p.smoke_result_json)
                                                THEN p.smoke_result_json ELSE '{}'
                                            END,
                                            '$.catalog_doc_count'
                                        ) AS INTEGER) > 0
                                        AND (
                                            COALESCE(TRIM(CAST(ai_json_extract(
                                                CASE WHEN ai_json_valid(p.smoke_result_json)
                                                    THEN p.smoke_result_json ELSE '{}'
                                                END,
                                                '$.matched_doc_id'
                                            ) AS TEXT)), '') <> ''
                                            OR COALESCE(TRIM(CAST(ai_json_extract(
                                                CASE WHEN ai_json_valid(p.smoke_result_json)
                                                    THEN p.smoke_result_json ELSE '{}'
                                                END,
                                                '$.matched_file_url'
                                            ) AS TEXT)), '') <> ''
                                        )
                                    )
                                    OR (
                                        ai_json_extract(
                                            CASE WHEN ai_json_valid(p.smoke_result_json)
                                                THEN p.smoke_result_json ELSE '{}'
                                            END,
                                            '$.status'
                                        ) = 'skipped_empty'
                                        AND COALESCE(CAST(ai_json_extract(
                                            CASE WHEN ai_json_valid(p.smoke_result_json)
                                                THEN p.smoke_result_json ELSE '{}'
                                            END,
                                            '$.catalog_doc_count'
                                        ) AS INTEGER), -1) = 0
                                        AND COALESCE(a.last_error, '') <>
                                            'empty ready_data requires manual publish confirmation'
                                    )
                                )
                                AND COALESCE(p.attempt_disposition, '') = ''
                                AND COALESCE(g.state, '') NOT IN (
                                    'claimed', 'delete_failed', 'deleted'
                                )
                            )
                        )
                    )
              )
            ORDER BY ss.updated_at, s.kb_id, s.profile
            LIMIT 1
            """,
            (now_iso, now_iso),
        ).fetchone()

    def claim_next_agentic_ready_automation(
        self,
        *,
        now: datetime | None = None,
        lease_seconds: int = 300,
        claim_token: str | None = None,
    ) -> dict[str, Any] | None:
        """Claim at most one latest pending generation under a durable global lease."""
        if int(lease_seconds) <= 0:
            raise ValueError("ready-data automation lease_seconds must be positive")
        if not self._table_exists("rag_knowledge_bases"):
            return None
        now_value = now or datetime.now(timezone.utc)
        if now_value.tzinfo is None:
            now_value = now_value.replace(tzinfo=timezone.utc)
        now_value = now_value.astimezone(timezone.utc)
        now_iso = now_value.isoformat()
        lease_expires_at = (now_value + timedelta(seconds=int(lease_seconds))).isoformat()
        if self._select_agentic_ready_automation_candidate(now_iso=now_iso) is None:
            return None
        token = str(claim_token or uuid.uuid4().hex)
        with self.transaction(immediate=True):
            lock_result = self._conn.execute(
                """
                INSERT INTO agentic_ready_automation_lock (
                    lock_name, claim_token, claimed_at, lease_expires_at, updated_at
                )
                VALUES ('global', ?, ?, ?, ?)
                ON CONFLICT(lock_name) DO UPDATE SET
                    claim_token = excluded.claim_token,
                    claimed_at = excluded.claimed_at,
                    lease_expires_at = excluded.lease_expires_at,
                    updated_at = excluded.updated_at
                WHERE agentic_ready_automation_lock.claim_token IS NULL
                   OR agentic_ready_automation_lock.lease_expires_at IS NULL
                   OR agentic_ready_automation_lock.lease_expires_at <= ?
                """,
                (token, now_iso, lease_expires_at, now_iso, now_iso),
            )
            if lock_result.rowcount != 1:
                return None
            candidate = self._select_agentic_ready_automation_candidate(now_iso=now_iso)
            if candidate is None:
                self._conn.execute(
                    """
                    UPDATE agentic_ready_automation_lock
                    SET claim_token = NULL, claimed_at = NULL,
                        lease_expires_at = NULL, updated_at = ?
                    WHERE lock_name = 'global' AND claim_token = ?
                    """,
                    (now_iso, token),
                )
                return None
            kb_id = str(candidate[0])
            profile = str(candidate[1])
            generation = int(candidate[2])
            prior_state = str(candidate[4] or "")
            prior_generation = int(candidate[6] or 0)
            prior_publication_id = str(candidate[8]) if candidate[8] else None
            if (
                prior_state == "awaiting_publish"
                and prior_publication_id
                and prior_generation < generation
                and str(candidate[9] or "") == "validated"
                and not str(candidate[10] or "")
            ):
                self.mark_agentic_ready_publication_superseded_generation(prior_publication_id)
            reusable_publication = bool(
                prior_publication_id
                and prior_generation == generation
                and bool(candidate[3])
                and str(candidate[9] or "") == "validated"
                and not str(candidate[10] or "")
                and str(candidate[11] or "") not in {"claimed", "delete_failed", "deleted"}
                and prior_state in {"awaiting_publish", "running"}
            )
            mode = "publish" if reusable_publication else "build"
            publication_id = prior_publication_id if reusable_publication else None
            claim_result = self._conn.execute(
                """
                INSERT INTO agentic_ready_automation (
                    kb_id, profile, automation_state, running_generation,
                    last_attempted_generation, claim_token, claimed_at,
                    lease_expires_at, last_attempt_publication_id,
                    last_success_at, last_error, updated_at
                )
                VALUES (?, ?, 'running', ?, ?, ?, ?, ?, ?, NULL, '', ?)
                ON CONFLICT(kb_id, profile) DO UPDATE SET
                    automation_state = 'running',
                    running_generation = excluded.running_generation,
                    last_attempted_generation = excluded.last_attempted_generation,
                    claim_token = excluded.claim_token,
                    claimed_at = excluded.claimed_at,
                    lease_expires_at = excluded.lease_expires_at,
                    last_attempt_publication_id = excluded.last_attempt_publication_id,
                    last_error = '',
                    updated_at = excluded.updated_at
                WHERE agentic_ready_automation.automation_state != 'running'
                   OR agentic_ready_automation.lease_expires_at IS NULL
                   OR agentic_ready_automation.lease_expires_at <= ?
                """,
                (
                    kb_id,
                    profile,
                    generation,
                    generation,
                    token,
                    now_iso,
                    lease_expires_at,
                    publication_id,
                    now_iso,
                    now_iso,
                ),
            )
            if claim_result.rowcount != 1:
                self._conn.execute(
                    """
                    UPDATE agentic_ready_automation_lock
                    SET claim_token = NULL, claimed_at = NULL,
                        lease_expires_at = NULL, updated_at = ?
                    WHERE lock_name = 'global' AND claim_token = ?
                    """,
                    (now_iso, token),
                )
                return None
        return {
            "kb_id": kb_id,
            "profile": profile,
            "generation": generation,
            "claim_token": token,
            "claimed_at": now_iso,
            "lease_expires_at": lease_expires_at,
            "mode": mode,
            "publication_id": publication_id,
            "expected_active_publication_id": str(candidate[12]) if candidate[12] else None,
            "expected_automatic_build_enabled": True,
            "expected_automatic_publish_enabled": bool(candidate[3]),
        }

    def check_agentic_ready_automation_claim(
        self,
        *,
        kb_id: str,
        profile: str,
        generation: int,
        claim_token: str,
        require_publish: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        normalized_profile = str(profile or "general").strip().lower() or "general"
        now_iso = self._agentic_ready_automation_timestamp(now)
        row = self._conn.execute(
            """
            SELECT a.automation_state, a.running_generation, a.claim_token,
                   a.lease_expires_at, l.claim_token, l.lease_expires_at,
                   s.automatic_build_enabled, s.automatic_publish_enabled,
                   ss.event_generation, ss.pending_evaluation_generation
            FROM agentic_ready_automation AS a
            JOIN agentic_ready_automation_lock AS l ON l.lock_name = 'global'
            JOIN agentic_ready_slots AS s
              ON s.kb_id = a.kb_id AND s.profile = a.profile
            JOIN agentic_ready_source_state AS ss
              ON ss.kb_id = a.kb_id AND ss.profile = a.profile
            WHERE a.kb_id = ? AND a.profile = ?
            LIMIT 1
            """,
            (kb_id, normalized_profile),
        ).fetchone()
        if not row:
            return {"claim_owned": False, "reason": "claim_missing"}
        owns_claim = bool(
            str(row[0]) == "running"
            and int(row[1] or -1) == int(generation)
            and str(row[2] or "") == claim_token
            and str(row[4] or "") == claim_token
            and str(row[3] or "") > now_iso
            and str(row[5] or "") > now_iso
        )
        if not owns_claim:
            reason = "claim_lost"
        elif (
            int(row[8] or 0) != int(generation) or row[9] is None or int(row[9]) != int(generation)
        ):
            reason = "generation_superseded"
        elif not bool(row[6]):
            reason = "automatic_build_disabled"
        elif require_publish and not bool(row[7]):
            reason = "automatic_publish_disabled"
        else:
            reason = "ok"
        return {
            "claim_owned": owns_claim,
            "reason": reason,
            "automatic_build_enabled": bool(row[6]),
            "automatic_publish_enabled": bool(row[7]),
            "event_generation": int(row[8] or 0),
            "pending_evaluation_generation": int(row[9]) if row[9] is not None else None,
        }

    def fence_agentic_ready_automation_prebuild(
        self,
        *,
        kb_id: str,
        profile: str,
        generation: int,
        claim_token: str,
        expected_active_publication_id: str | None,
        expected_automatic_build_enabled: bool,
        expected_automatic_publish_enabled: bool,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Fence a claimed generation immediately before artifact-producing work."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        with self.transaction(immediate=True):
            fence = self.check_agentic_ready_automation_claim(
                kb_id=kb_id,
                profile=normalized_profile,
                generation=int(generation),
                claim_token=claim_token,
                now=now,
            )
            reason = str(fence.get("reason") or "claim_lost")
            if reason != "ok":
                if fence.get("claim_owned") and reason in {
                    "generation_superseded",
                    "automatic_build_disabled",
                }:
                    finished = self.finish_agentic_ready_automation_claim(
                        kb_id=kb_id,
                        profile=normalized_profile,
                        generation=int(generation),
                        claim_token=claim_token,
                        automation_state="pending",
                        now=now,
                    )
                    return {
                        **fence,
                        "action": "superseded" if reason == "generation_superseded" else "pending",
                        "reason": reason,
                        "claim_owned": bool(finished),
                    }
                return {**fence, "action": "claim_lost", "reason": reason}

            flags_match = bool(fence["automatic_build_enabled"]) == bool(
                expected_automatic_build_enabled
            ) and bool(fence["automatic_publish_enabled"]) == bool(
                expected_automatic_publish_enabled
            )
            if not flags_match:
                finished = self.finish_agentic_ready_automation_claim(
                    kb_id=kb_id,
                    profile=normalized_profile,
                    generation=int(generation),
                    claim_token=claim_token,
                    automation_state="pending",
                    now=now,
                )
                return {
                    **fence,
                    "action": "pending" if finished else "claim_lost",
                    "reason": "automation_flags_changed",
                }

            slot = self._conn.execute(
                """
                SELECT active_publication_id
                FROM agentic_ready_slots
                WHERE kb_id = ? AND profile = ?
                LIMIT 1
                """,
                (kb_id, normalized_profile),
            ).fetchone()
            actual_active_id = str(slot[0]) if slot and slot[0] else None
            if actual_active_id != expected_active_publication_id:
                error = "ready_data automation lost expected-active prebuild CAS"
                finished = self.finish_agentic_ready_automation_claim(
                    kb_id=kb_id,
                    profile=normalized_profile,
                    generation=int(generation),
                    claim_token=claim_token,
                    automation_state="failed",
                    error_message=error,
                    now=now,
                )
                return {
                    **fence,
                    "action": "failed" if finished else "claim_lost",
                    "reason": "active_publication_changed",
                    "error": error,
                }
            return {**fence, "action": "build", "reason": "ok"}

    def settle_agentic_ready_automation_up_to_date(
        self,
        *,
        kb_id: str,
        profile: str,
        generation: int,
        claim_token: str,
        expected_active_publication_id: str,
        expected_automatic_build_enabled: bool,
        expected_automatic_publish_enabled: bool,
        source_version_kind: str,
        source_version_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Settle a healthy matching active publication without creating a candidate."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        normalized_kind = str(source_version_kind or "").strip().lower()
        normalized_source_id = str(source_version_id or "").strip()
        if not normalized_kind or not normalized_source_id:
            raise ValueError("source_version_kind and source_version_id are required")
        with self.transaction(immediate=True):
            prebuild = self.fence_agentic_ready_automation_prebuild(
                kb_id=kb_id,
                profile=normalized_profile,
                generation=int(generation),
                claim_token=claim_token,
                expected_active_publication_id=expected_active_publication_id,
                expected_automatic_build_enabled=expected_automatic_build_enabled,
                expected_automatic_publish_enabled=expected_automatic_publish_enabled,
                now=now,
            )
            if prebuild["action"] != "build":
                return prebuild
            active = self._conn.execute(
                """
                SELECT p.source_version_kind, p.source_version_id, p.status
                FROM agentic_ready_slots AS s
                JOIN agentic_ready_publications AS p
                  ON p.publication_id = s.active_publication_id
                WHERE s.kb_id = ? AND s.profile = ?
                  AND s.active_publication_id = ?
                LIMIT 1
                """,
                (kb_id, normalized_profile, expected_active_publication_id),
            ).fetchone()
            active_matches = bool(
                active
                and str(active[2] or "") == "active"
                and str(active[0] or "").strip().lower() == normalized_kind
                and str(active[1] or "").strip() == normalized_source_id
            )
            if not active_matches:
                error = "ready_data active source identity changed before up-to-date settlement"
                finished = self.finish_agentic_ready_automation_claim(
                    kb_id=kb_id,
                    profile=normalized_profile,
                    generation=int(generation),
                    claim_token=claim_token,
                    automation_state="failed",
                    publication_id=expected_active_publication_id,
                    error_message=error,
                    now=now,
                )
                return {
                    "action": "failed" if finished else "claim_lost",
                    "reason": "active_source_identity_changed",
                    "error": error,
                }
            source_state = self.record_agentic_ready_source_evaluation(
                kb_id=kb_id,
                profile=normalized_profile,
                evaluated_generation=int(generation),
                source_version_kind=normalized_kind,
                source_version_id=normalized_source_id,
            )
            finished = self.finish_agentic_ready_automation_claim(
                kb_id=kb_id,
                profile=normalized_profile,
                generation=int(generation),
                claim_token=claim_token,
                automation_state="succeeded",
                publication_id=None,
                success=True,
                now=now,
            )
            if not finished:
                raise RuntimeError("ready-data up-to-date settlement lost its completion claim")
        return {
            "action": "up_to_date",
            "reason": "source_identity_matches_active",
            "source_state": source_state,
        }

    def heartbeat_agentic_ready_automation_claim(
        self,
        *,
        kb_id: str,
        profile: str,
        generation: int,
        claim_token: str,
        now: datetime | None = None,
        lease_seconds: int = 300,
    ) -> bool:
        if int(lease_seconds) <= 0:
            raise ValueError("ready-data automation lease_seconds must be positive")
        now_value = now or datetime.now(timezone.utc)
        if now_value.tzinfo is None:
            now_value = now_value.replace(tzinfo=timezone.utc)
        now_value = now_value.astimezone(timezone.utc)
        now_iso = now_value.isoformat()
        lease_expires_at = (now_value + timedelta(seconds=int(lease_seconds))).isoformat()
        normalized_profile = str(profile or "general").strip().lower() or "general"
        try:
            with self.transaction(immediate=True):
                pair_result = self._conn.execute(
                    """
                    UPDATE agentic_ready_automation
                    SET lease_expires_at = ?, updated_at = ?
                    WHERE kb_id = ? AND profile = ?
                      AND automation_state = 'running'
                      AND running_generation = ? AND claim_token = ?
                      AND lease_expires_at > ?
                    """,
                    (
                        lease_expires_at,
                        now_iso,
                        kb_id,
                        normalized_profile,
                        int(generation),
                        claim_token,
                        now_iso,
                    ),
                )
                lock_result = self._conn.execute(
                    """
                    UPDATE agentic_ready_automation_lock
                    SET lease_expires_at = ?, updated_at = ?
                    WHERE lock_name = 'global' AND claim_token = ?
                      AND lease_expires_at > ?
                    """,
                    (lease_expires_at, now_iso, claim_token, now_iso),
                )
                if pair_result.rowcount != 1 or lock_result.rowcount != 1:
                    raise RuntimeError("ready-data automation heartbeat lost its claim")
        except RuntimeError:
            return False
        return True

    def finish_agentic_ready_automation_claim(
        self,
        *,
        kb_id: str,
        profile: str,
        generation: int,
        claim_token: str,
        automation_state: str,
        publication_id: str | None = None,
        error_message: str = "",
        success: bool = False,
        now: datetime | None = None,
    ) -> bool:
        allowed_states = {"awaiting_publish", "succeeded", "failed", "pending"}
        if automation_state not in allowed_states:
            raise ValueError("invalid ready-data automation completion state")
        normalized_profile = str(profile or "general").strip().lower() or "general"
        now_iso = self._agentic_ready_automation_timestamp(now)
        with self.transaction(immediate=True):
            lock_row = self._conn.execute("""
                SELECT claim_token FROM agentic_ready_automation_lock
                WHERE lock_name = 'global'
                """).fetchone()
            if not lock_row or str(lock_row[0] or "") != claim_token:
                return False
            result = self._conn.execute(
                """
                UPDATE agentic_ready_automation
                SET automation_state = ?, running_generation = NULL,
                    claim_token = NULL, claimed_at = NULL, lease_expires_at = NULL,
                    last_attempt_publication_id = ?,
                    last_success_at = CASE WHEN ? != 0 THEN ? ELSE last_success_at END,
                    last_error = ?, updated_at = ?
                WHERE kb_id = ? AND profile = ?
                  AND automation_state = 'running'
                  AND running_generation = ? AND claim_token = ?
                """,
                (
                    automation_state,
                    publication_id,
                    int(bool(success)),
                    now_iso,
                    str(error_message or ""),
                    now_iso,
                    kb_id,
                    normalized_profile,
                    int(generation),
                    claim_token,
                ),
            )
            if result.rowcount != 1:
                return False
            lock_result = self._conn.execute(
                """
                UPDATE agentic_ready_automation_lock
                SET claim_token = NULL, claimed_at = NULL,
                    lease_expires_at = NULL, updated_at = ?
                WHERE lock_name = 'global' AND claim_token = ?
                """,
                (now_iso, claim_token),
            )
            if lock_result.rowcount != 1:
                raise RuntimeError("ready-data automation completion lost its global claim")
        return True

    def finalize_agentic_ready_automation_build(
        self,
        *,
        kb_id: str,
        profile: str,
        generation: int,
        claim_token: str,
        publication_id: str,
        require_manual_publish_confirmation: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically fence a validated build before waiting or moving to publish."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        with self.transaction(immediate=True):
            fence = self.check_agentic_ready_automation_claim(
                kb_id=kb_id,
                profile=normalized_profile,
                generation=int(generation),
                claim_token=claim_token,
                now=now,
            )
            reason = str(fence.get("reason") or "claim_lost")
            if reason == "generation_superseded":
                self.mark_agentic_ready_publication_superseded_generation(publication_id)
                finished = self.finish_agentic_ready_automation_claim(
                    kb_id=kb_id,
                    profile=normalized_profile,
                    generation=int(generation),
                    claim_token=claim_token,
                    automation_state="pending",
                    publication_id=publication_id,
                    now=now,
                )
                if not finished:
                    raise RuntimeError("ready-data superseded build lost its automation claim")
                return {"action": "superseded", "reason": reason, **fence}
            if not fence.get("claim_owned"):
                return {"action": "claim_lost", "reason": reason, **fence}
            if require_manual_publish_confirmation:
                error = "empty ready_data requires manual publish confirmation"
                finished = self.finish_agentic_ready_automation_claim(
                    kb_id=kb_id,
                    profile=normalized_profile,
                    generation=int(generation),
                    claim_token=claim_token,
                    automation_state="awaiting_publish",
                    publication_id=publication_id,
                    error_message=error,
                    success=True,
                    now=now,
                )
                if not finished:
                    raise RuntimeError("empty ready-data build lost its automation claim")
                return {
                    "action": "awaiting_manual_confirmation",
                    "reason": "empty_kb_requires_manual_publish_confirmation",
                    **fence,
                }
            if reason == "automatic_build_disabled" or not fence.get("automatic_publish_enabled"):
                finished = self.finish_agentic_ready_automation_claim(
                    kb_id=kb_id,
                    profile=normalized_profile,
                    generation=int(generation),
                    claim_token=claim_token,
                    automation_state="awaiting_publish",
                    publication_id=publication_id,
                    success=True,
                    now=now,
                )
                if not finished:
                    raise RuntimeError("ready-data validated build lost its automation claim")
                return {"action": "awaiting_publish", "reason": reason, **fence}
            return {"action": "publish", "reason": "ok", **fence}

    def mark_agentic_ready_source_event(
        self,
        *,
        kb_id: str,
        profile: str = "general",
        reason: str,
    ) -> dict[str, Any]:
        """Atomically coalesce an event, nesting via savepoint in a caller transaction."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        normalized_reason = str(reason or "").strip().lower()
        severity = self._AGENTIC_READY_SOURCE_EVENT_SEVERITY.get(normalized_reason)
        if severity is None:
            raise ValueError(f"unsupported ready-data source event reason: {normalized_reason}")
        now = self._utcnow_iso()
        with self.transaction(immediate=True):
            kb_exists = self._conn.execute(
                "SELECT 1 FROM rag_knowledge_bases WHERE kb_id = ? LIMIT 1",
                (kb_id,),
            ).fetchone()
            if not kb_exists:
                raise ValueError("knowledge base not found")
            self._conn.execute(
                """
                INSERT INTO agentic_ready_source_state (
                    kb_id, profile, event_generation,
                    pending_evaluation_generation, evaluated_generation,
                    pending_severity, pending_reasons_json,
                    evaluated_severity, evaluated_reasons_json,
                    evaluated_source_version_kind, evaluated_source_version_id,
                    evaluated_at, created_at, updated_at
                )
                VALUES (?, ?, 0, NULL, 0, 'none', '[]', 'none', '[]', '', '', NULL, ?, ?)
                ON CONFLICT(kb_id, profile) DO NOTHING
                """,
                (kb_id, normalized_profile, now, now),
            )
            row = self._conn.execute(
                """
                SELECT event_generation, pending_severity, pending_reasons_json
                FROM agentic_ready_source_state
                WHERE kb_id = ? AND profile = ?
                """,
                (kb_id, normalized_profile),
            ).fetchone()
            if not row:
                raise RuntimeError("ready-data source state could not be initialized")
            generation = int(row[0] or 0) + 1
            reasons = self._agentic_ready_json_list(row[2])
            if normalized_reason not in reasons:
                reasons.append(normalized_reason)
            pending_severity = self._agentic_ready_severity_max(
                str(row[1] or "none"),
                severity,
            )
            result = self._conn.execute(
                """
                UPDATE agentic_ready_source_state
                SET event_generation = ?, pending_evaluation_generation = ?,
                    pending_severity = ?, pending_reasons_json = ?, updated_at = ?
                WHERE kb_id = ? AND profile = ?
                """,
                (
                    generation,
                    generation,
                    pending_severity,
                    json.dumps(reasons, ensure_ascii=False),
                    now,
                    kb_id,
                    normalized_profile,
                ),
            )
            if result.rowcount != 1:
                raise RuntimeError("ready-data source event generation update failed")
        return self.get_agentic_ready_source_state(
            kb_id=kb_id,
            profile=normalized_profile,
        )

    def mark_agentic_ready_source_event_for_kb(
        self,
        *,
        kb_id: str,
        reason: str,
    ) -> list[dict[str, Any]]:
        """Mark one event for every ready-data profile known to a knowledge base."""
        with self.transaction(immediate=True):
            rows = self._conn.execute(
                """
                SELECT profile FROM agentic_ready_source_state WHERE kb_id = ?
                UNION
                SELECT profile FROM agentic_ready_slots WHERE kb_id = ?
                UNION
                SELECT profile FROM agentic_ready_manifests WHERE kb_id = ?
                UNION
                SELECT profile FROM agentic_ready_publications WHERE kb_id = ?
                UNION
                SELECT manifest_profile FROM rag_knowledge_bases WHERE kb_id = ?
                """,
                (kb_id, kb_id, kb_id, kb_id, kb_id),
            ).fetchall()
            profiles = {
                normalized for row in rows if (normalized := str(row[0] or "").strip().lower())
            }
            if not profiles:
                profiles = {"general"}
            return [
                self.mark_agentic_ready_source_event(
                    kb_id=kb_id,
                    profile=profile,
                    reason=reason,
                )
                for profile in sorted(profiles)
            ]

    def record_agentic_ready_source_evaluation(
        self,
        *,
        kb_id: str,
        profile: str = "general",
        evaluated_generation: int,
        source_version_kind: str,
        source_version_id: str,
    ) -> dict[str, Any]:
        """Record the authoritative builder source version for the latest generation."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        normalized_kind = str(source_version_kind or "").strip().lower()
        normalized_source_id = str(source_version_id or "").strip()
        if not normalized_kind or not normalized_source_id:
            raise ValueError("source_version_kind and source_version_id are required")
        generation = int(evaluated_generation)
        now = self._utcnow_iso()
        with self.transaction(immediate=True):
            row = self._conn.execute(
                """
                SELECT event_generation, pending_evaluation_generation,
                       pending_severity, pending_reasons_json,
                       evaluated_severity, evaluated_reasons_json,
                       evaluated_source_version_kind, evaluated_source_version_id
                FROM agentic_ready_source_state
                WHERE kb_id = ? AND profile = ?
                """,
                (kb_id, normalized_profile),
            ).fetchone()
            if not row:
                raise ValueError("ready-data source evaluation has no pending source event")
            current_generation = int(row[0] or 0)
            pending_generation = int(row[1]) if row[1] is not None else None
            if generation != current_generation or pending_generation != current_generation:
                raise ValueError("evaluation must target the latest event generation")

            publication_state = self.get_agentic_ready_publication_state(
                kb_id=kb_id,
                profile=normalized_profile,
            )
            active = publication_state.get("active_publication")
            manifest = self.get_agentic_ready_manifest(
                kb_id=kb_id,
                profile=normalized_profile,
            )
            serving_record = active or manifest
            active_kind = (
                str((serving_record or {}).get("source_version_kind") or "").strip().lower()
            )
            active_source_id = str((serving_record or {}).get("source_version_id") or "").strip()
            has_serving_record = bool(
                serving_record and (serving_record or {}).get("status") in {"ready", "active"}
            )
            source_identity_comparable = bool(active_kind and active_source_id)
            source_mismatch = bool(
                has_serving_record
                and source_identity_comparable
                and (active_kind != normalized_kind or active_source_id != normalized_source_id)
            )
            pending_reasons = self._agentic_ready_json_list(row[3])
            previous_severity = str(row[4] or "none")
            previous_reasons = self._agentic_ready_json_list(row[5])
            previous_kind = str(row[6] or "").strip().lower()
            previous_source_id = str(row[7] or "").strip()
            previous_authority_unresolved = bool(
                has_serving_record
                and previous_kind
                and previous_source_id
                and (active_kind != previous_kind or active_source_id != previous_source_id)
            )
            inherited_severity = previous_severity if previous_authority_unresolved else "none"
            inherited_reasons = previous_reasons if previous_authority_unresolved else []
            source_matches = bool(
                has_serving_record
                and source_identity_comparable
                and active_kind == normalized_kind
                and active_source_id == normalized_source_id
            )
            if source_matches:
                evaluated_severity = "none"
                evaluated_reasons: list[str] = []
            elif source_mismatch:
                evaluated_severity = self._agentic_ready_severity_max(
                    inherited_severity,
                    str(row[2] or "none"),
                )
                if evaluated_severity == "none":
                    evaluated_severity = "soft_stale"
                evaluated_reasons = list(dict.fromkeys([*inherited_reasons, *pending_reasons]))
                if not evaluated_reasons:
                    evaluated_reasons = ["source_version_changed"]
            else:
                evaluated_severity = self._agentic_ready_severity_max(
                    inherited_severity if inherited_severity == "hard_stale" else "none",
                    str(row[2] or "none") if str(row[2] or "none") == "hard_stale" else "none",
                )
                evaluated_reasons = (
                    list(dict.fromkeys([*inherited_reasons, *pending_reasons]))
                    if evaluated_severity == "hard_stale"
                    else []
                )
            result = self._conn.execute(
                """
                UPDATE agentic_ready_source_state
                SET pending_evaluation_generation = NULL,
                    evaluated_generation = ?, pending_severity = 'none',
                    pending_reasons_json = '[]', evaluated_severity = ?,
                    evaluated_reasons_json = ?,
                    evaluated_source_version_kind = ?,
                    evaluated_source_version_id = ?, evaluated_at = ?, updated_at = ?
                WHERE kb_id = ? AND profile = ?
                  AND event_generation = ?
                  AND pending_evaluation_generation = ?
                """,
                (
                    generation,
                    evaluated_severity,
                    json.dumps(evaluated_reasons, ensure_ascii=False),
                    normalized_kind,
                    normalized_source_id,
                    now,
                    now,
                    kb_id,
                    normalized_profile,
                    generation,
                    generation,
                ),
            )
            if result.rowcount != 1:
                raise RuntimeError("ready-data source evaluation lost its generation guard")
            self._conn.execute(
                """
                UPDATE agentic_ready_automation
                SET automation_state = 'succeeded', last_error = ''
                WHERE kb_id = ? AND profile = ?
                  AND automation_state = 'pending'
                  AND running_generation IS NULL
                  AND claim_token IS NULL
                """,
                (kb_id, normalized_profile),
            )
        return self.get_agentic_ready_source_state(
            kb_id=kb_id,
            profile=normalized_profile,
        )

    def get_agentic_ready_source_state(
        self,
        *,
        kb_id: str,
        profile: str = "general",
    ) -> dict[str, Any]:
        """Derive serving safety from durable events and authoritative source identity."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        row = self._conn.execute(
            """
            SELECT event_generation, pending_evaluation_generation,
                   evaluated_generation, pending_severity, pending_reasons_json,
                   evaluated_severity, evaluated_reasons_json,
                   evaluated_source_version_kind, evaluated_source_version_id,
                   evaluated_at, created_at, updated_at
            FROM agentic_ready_source_state
            WHERE kb_id = ? AND profile = ?
            LIMIT 1
            """,
            (kb_id, normalized_profile),
        ).fetchone()
        publication_state = self.get_agentic_ready_publication_state(
            kb_id=kb_id,
            profile=normalized_profile,
        )
        active = publication_state.get("active_publication")
        manifest = self.get_agentic_ready_manifest(
            kb_id=kb_id,
            profile=normalized_profile,
        )
        serving_record = active or manifest
        active_kind = str((serving_record or {}).get("source_version_kind") or "").strip().lower()
        active_source_id = str((serving_record or {}).get("source_version_id") or "").strip()
        source_identity_comparable = bool(active_kind and active_source_id)
        if not row:
            return {
                "kb_id": kb_id,
                "profile": normalized_profile,
                "has_source_state": False,
                "state": "legacy_fallback",
                "event_generation": 0,
                "pending_evaluation_generation": None,
                "evaluated_generation": 0,
                "pending_evaluation": False,
                "pending_severity": "none",
                "pending_reasons": [],
                "evaluated_source_version_kind": "",
                "evaluated_source_version_id": "",
                "active_source_version_kind": active_kind,
                "active_source_version_id": active_source_id,
                "source_identity_comparable": source_identity_comparable,
                "legacy_heuristic_required": not source_identity_comparable,
                "legacy_hard_gate": False,
                "stale_confirmed": False,
                "stale_severity": "none",
                "stale_reasons": [],
                "serving_stale": False,
                "serving_allowed": True,
                "automatic_build_enabled": publication_state["automatic_build_enabled"],
                "automatic_publish_enabled": publication_state["automatic_publish_enabled"],
                "evaluated_at": None,
                "updated_at": None,
            }

        event_generation = int(row[0] or 0)
        pending_generation = int(row[1]) if row[1] is not None else None
        evaluated_generation = int(row[2] or 0)
        pending_evaluation = bool(
            pending_generation is not None and pending_generation > evaluated_generation
        )
        pending_severity = str(row[3] or "none") if pending_evaluation else "none"
        pending_reasons = self._agentic_ready_json_list(row[4]) if pending_evaluation else []
        evaluated_kind = str(row[7] or "").strip().lower()
        evaluated_source_id = str(row[8] or "").strip()
        has_serving_record = bool(
            serving_record and (serving_record or {}).get("status") in {"ready", "active"}
        )
        confirmed_pending_content_change = bool(
            has_serving_record
            and pending_severity == "soft_stale"
            and "chunk_content_updated" in pending_reasons
        )
        source_mismatch = bool(
            has_serving_record
            and source_identity_comparable
            and evaluated_kind
            and evaluated_source_id
            and (active_kind != evaluated_kind or active_source_id != evaluated_source_id)
        )
        evaluated_severity = str(row[5] or "none") if source_mismatch else "none"
        if source_mismatch and evaluated_severity == "none":
            evaluated_severity = "soft_stale"
        legacy_hard_gate = bool(
            has_serving_record
            and not source_identity_comparable
            and str(row[5] or "none") == "hard_stale"
        )
        if legacy_hard_gate:
            evaluated_severity = "hard_stale"
        effective_severity = self._agentic_ready_severity_max(
            (
                pending_severity
                if pending_severity == "hard_stale" or confirmed_pending_content_change
                else "none"
            ),
            evaluated_severity,
        )
        stale_confirmed = bool(
            (source_mismatch and evaluated_severity != "none") or confirmed_pending_content_change
        )
        serving_stale = effective_severity in {"soft_stale", "hard_stale"}
        state = (
            "stale"
            if stale_confirmed
            else (
                "pending_evaluation"
                if pending_evaluation
                else ("legacy_hard_gate" if legacy_hard_gate else "fresh")
            )
        )
        reasons = (
            self._agentic_ready_json_list(row[6]) if source_mismatch or legacy_hard_gate else []
        )
        if source_mismatch and not reasons:
            reasons = ["source_version_changed"]
        if pending_evaluation:
            reasons = list(dict.fromkeys([*reasons, *pending_reasons]))
        return {
            "kb_id": kb_id,
            "profile": normalized_profile,
            "has_source_state": True,
            "state": state,
            "event_generation": event_generation,
            "pending_evaluation_generation": pending_generation,
            "evaluated_generation": evaluated_generation,
            "pending_evaluation": pending_evaluation,
            "pending_severity": pending_severity,
            "pending_reasons": pending_reasons,
            "evaluated_source_version_kind": evaluated_kind,
            "evaluated_source_version_id": evaluated_source_id,
            "active_source_version_kind": active_kind,
            "active_source_version_id": active_source_id,
            "source_identity_comparable": source_identity_comparable,
            "legacy_heuristic_required": not source_identity_comparable,
            "legacy_hard_gate": legacy_hard_gate,
            "stale_confirmed": stale_confirmed,
            "stale_severity": effective_severity,
            "stale_reasons": reasons,
            "serving_stale": serving_stale,
            "serving_allowed": effective_severity != "hard_stale",
            "automatic_build_enabled": publication_state["automatic_build_enabled"],
            "automatic_publish_enabled": publication_state["automatic_publish_enabled"],
            "evaluated_at": row[9],
            "updated_at": row[11],
        }

    def get_agentic_ready_publication_state(
        self,
        *,
        kb_id: str,
        profile: str = "general",
    ) -> dict[str, Any]:
        normalized_profile = str(profile or "general").strip().lower() or "general"
        row = self._conn.execute(
            """
            SELECT active_publication_id, previous_publication_id,
                   automatic_build_enabled, automatic_publish_enabled,
                   publication_revision, updated_at
            FROM agentic_ready_slots
            WHERE kb_id = ? AND profile = ?
            LIMIT 1
            """,
            (kb_id, normalized_profile),
        ).fetchone()
        active_id = str(row[0]) if row and row[0] else None
        previous_id = str(row[1]) if row and row[1] else None
        return {
            "kb_id": kb_id,
            "profile": normalized_profile,
            "active_publication_id": active_id,
            "previous_publication_id": previous_id,
            "automatic_build_enabled": bool(row[2]) if row else False,
            "automatic_publish_enabled": bool(row[3]) if row else False,
            "publication_revision": int(row[4] or 0) if row else 0,
            "updated_at": row[5] if row else None,
            "active_publication": (
                self.get_agentic_ready_publication(active_id) if active_id else None
            ),
            "previous_publication": (
                self.get_agentic_ready_publication(previous_id) if previous_id else None
            ),
        }

    def _publish_agentic_ready_manifest_row(self, publication: dict[str, Any]) -> None:
        self.upsert_agentic_ready_manifest(
            kb_id=str(publication["kb_id"]),
            profile=str(publication["profile"]),
            profile_version=str(publication["profile_version"]),
            status="ready",
            output_dir=str(publication["output_dir"]),
            artifact_files=list(publication["artifact_files"]),
            doc_count=int(publication["doc_count"]),
            section_count=int(publication["section_count"]),
            built_at=publication.get("built_at"),
            schema_versions=dict(publication["schema_versions"]),
            error_message="",
            publication_id=str(publication["publication_id"]),
            index_version_id=publication["index_version_id"],
            source_version_kind=str(publication["source_version_kind"]),
            source_version_id=str(publication["source_version_id"]),
            artifact_digest=str(publication["artifact_digest"]),
        )

    def publish_agentic_ready_publication(
        self,
        publication_id: str,
        *,
        expected_active_publication_id: str | None,
        preserve_expected_active_as_previous: bool = True,
        invalidated_expected_active_error: str = "",
    ) -> dict[str, Any]:
        """CAS-promote a validated attempt and optionally retain its predecessor."""
        now = self._utcnow_iso()
        with self.transaction():
            candidate_lock = self._conn.execute(
                """
                UPDATE agentic_ready_publications
                SET updated_at = updated_at
                WHERE publication_id = ?
                """,
                (publication_id,),
            )
            if candidate_lock.rowcount != 1:
                raise ValueError("ready-data publication not found")
            publication = self.get_agentic_ready_publication(publication_id)
            if not publication:
                raise ValueError("ready-data publication not found")
            if publication["attempt_disposition"]:
                raise ValueError("ready-data publication attempt disposition prevents publication")
            if publication["gc_state"] in {"claimed", "delete_failed", "deleted"}:
                raise ValueError("ready-data publication is already under garbage collection")
            if self._agentic_ready_paths_conflict(
                publication_id,
                str(publication["output_dir"]),
                include_manifests=not str(publication["source_version_kind"]).startswith("legacy"),
            ):
                raise ValueError("ready-data publication output path is already reserved")
            kb_id = str(publication["kb_id"])
            profile = str(publication["profile"])
            self._conn.execute(
                """
                INSERT INTO agentic_ready_slots (
                    kb_id, profile, active_publication_id, previous_publication_id,
                    automatic_build_enabled, automatic_publish_enabled, updated_at
                )
                VALUES (?, ?, NULL, NULL, 0, 0, ?)
                ON CONFLICT(kb_id, profile) DO NOTHING
                """,
                (kb_id, profile, now),
            )
            current = self.get_agentic_ready_publication_state(kb_id=kb_id, profile=profile)
            if current["active_publication_id"] == publication_id:
                self._conn.execute(
                    "DELETE FROM agentic_ready_publication_gc WHERE publication_id = ?",
                    (publication_id,),
                )
                current["idempotent"] = True
                current["cas_won"] = True
                return current

            if publication["status"] != "validated":
                raise ValueError("only validated ready-data publications can be published")

            if current["active_publication_id"] != expected_active_publication_id:
                current["idempotent"] = False
                current["cas_won"] = False
                return current

            previous_active_id = expected_active_publication_id
            old_previous_id = current["previous_publication_id"]
            next_previous_id = previous_active_id if preserve_expected_active_as_previous else None
            slot_update = self._conn.execute(
                """
                UPDATE agentic_ready_slots
                SET active_publication_id = ?, previous_publication_id = ?,
                    publication_revision = publication_revision + 1,
                    updated_at = ?
                WHERE kb_id = ? AND profile = ? AND active_publication_id IS NOT DISTINCT FROM ?
                """,
                (
                    publication_id,
                    next_previous_id,
                    now,
                    kb_id,
                    profile,
                    expected_active_publication_id,
                ),
            )
            if slot_update.rowcount != 1:
                current = self.get_agentic_ready_publication_state(kb_id=kb_id, profile=profile)
                current["idempotent"] = False
                current["cas_won"] = False
                return current

            if old_previous_id and old_previous_id not in {previous_active_id, publication_id}:
                self._conn.execute(
                    "UPDATE agentic_ready_publications SET status = 'validated', updated_at = ? WHERE publication_id = ?",
                    (now, old_previous_id),
                )
            if previous_active_id:
                if preserve_expected_active_as_previous:
                    self._conn.execute(
                        "UPDATE agentic_ready_publications SET status = 'previous', updated_at = ? WHERE publication_id = ?",
                        (now, previous_active_id),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE agentic_ready_publications
                        SET status = 'failed', error_message = ?, updated_at = ?
                        WHERE publication_id = ?
                        """,
                        (
                            invalidated_expected_active_error
                            or "active ready_data failed publication validation",
                            now,
                            previous_active_id,
                        ),
                    )
            self._conn.execute(
                """
                UPDATE agentic_ready_publications
                SET status = 'active', published_at = ?, updated_at = ?
                WHERE publication_id = ?
                """,
                (now, now, publication_id),
            )
            self._conn.execute(
                "DELETE FROM agentic_ready_publication_gc WHERE publication_id = ?",
                (publication_id,),
            )
            self._publish_agentic_ready_manifest_row(publication)

        state = self.get_agentic_ready_publication_state(kb_id=kb_id, profile=profile)
        state["idempotent"] = False
        state["cas_won"] = True
        return state

    def publish_claimed_agentic_ready_publication(
        self,
        publication_id: str,
        *,
        kb_id: str,
        profile: str,
        generation: int,
        claim_token: str,
        expected_active_publication_id: str | None,
        preserve_expected_active_as_previous: bool = True,
        invalidated_expected_active_error: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Fence an automatic publish and source settlement in one SQLite transaction."""
        normalized_profile = str(profile or "general").strip().lower() or "general"
        with self.transaction(immediate=True):
            fence = self.check_agentic_ready_automation_claim(
                kb_id=kb_id,
                profile=normalized_profile,
                generation=int(generation),
                claim_token=claim_token,
                require_publish=True,
                now=now,
            )
            if fence["reason"] != "ok":
                state = self.get_agentic_ready_publication_state(
                    kb_id=kb_id,
                    profile=normalized_profile,
                )
                state["automation_fence_won"] = False
                state["automation_fence_reason"] = fence["reason"]
                state["cas_won"] = False
                return state
            publication = self.get_agentic_ready_publication(publication_id)
            if not publication:
                raise ValueError("ready-data publication not found")
            if (
                str(publication["kb_id"]) != kb_id
                or str(publication["profile"]) != normalized_profile
            ):
                raise ValueError("ready-data automation publication scope mismatch")
            state = self.publish_agentic_ready_publication(
                publication_id,
                expected_active_publication_id=expected_active_publication_id,
                preserve_expected_active_as_previous=preserve_expected_active_as_previous,
                invalidated_expected_active_error=invalidated_expected_active_error,
            )
            state["automation_fence_won"] = True
            state["automation_fence_reason"] = "ok"
            if not state.get("cas_won"):
                return state
            self.record_agentic_ready_source_evaluation(
                kb_id=kb_id,
                profile=normalized_profile,
                evaluated_generation=int(generation),
                source_version_kind=str(publication["source_version_kind"]),
                source_version_id=str(publication["source_version_id"]),
            )
            finished = self.finish_agentic_ready_automation_claim(
                kb_id=kb_id,
                profile=normalized_profile,
                generation=int(generation),
                claim_token=claim_token,
                automation_state="succeeded",
                publication_id=publication_id,
                success=True,
                now=now,
            )
            if not finished:
                raise RuntimeError("ready-data automation publish lost its completion claim")
        state = self.get_agentic_ready_publication_state(
            kb_id=kb_id,
            profile=normalized_profile,
        )
        state["automation_fence_won"] = True
        state["automation_fence_reason"] = "ok"
        state["cas_won"] = True
        return state

    def rollback_agentic_ready_publication(
        self,
        *,
        kb_id: str,
        profile: str = "general",
        expected_active_publication_id: str,
        expected_previous_publication_id: str,
        validated_previous_publication_id: str,
        validate_previous_publication: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """CAS-swap slots after the caller explicitly validates the previous artifact."""
        if (
            not validated_previous_publication_id
            or validated_previous_publication_id != expected_previous_publication_id
        ):
            raise ValueError("previous ready-data publication was not explicitly validated")
        normalized_profile = str(profile or "general").strip().lower() or "general"
        now = self._utcnow_iso()
        with self.transaction():
            self._conn.execute(
                """
                UPDATE agentic_ready_slots
                SET updated_at = updated_at
                WHERE kb_id = ? AND profile = ?
                """,
                (kb_id, normalized_profile),
            )
            current = self.get_agentic_ready_publication_state(
                kb_id=kb_id, profile=normalized_profile
            )
            active_id = current["active_publication_id"]
            previous_id = current["previous_publication_id"]
            if not active_id or not previous_id:
                raise ValueError("no previous validated ready-data publication is available")
            if (
                active_id != expected_active_publication_id
                or previous_id != expected_previous_publication_id
            ):
                current["rolled_back"] = False
                current["cas_won"] = False
                return current
            active = self.get_agentic_ready_publication(str(active_id))
            if (
                not active
                or not agentic_ready_publication_matches_scope(
                    active,
                    kb_id=kb_id,
                    profile=normalized_profile,
                )
                or active.get("status") != "active"
            ):
                raise ValueError("active ready-data publication scope or status is invalid")
            previous = self.get_agentic_ready_publication(str(previous_id))
            if (
                not previous
                or not agentic_ready_publication_matches_scope(
                    previous,
                    kb_id=kb_id,
                    profile=normalized_profile,
                )
                or previous.get("status") != "previous"
            ):
                raise ValueError("previous ready-data publication is not validated")
            if validate_previous_publication is not None and not validate_previous_publication(
                previous
            ):
                raise ValueError("previous ready-data publication failed integrity validation")
            if previous["gc_state"] in {"claimed", "delete_failed", "deleted"}:
                raise ValueError("previous ready-data publication is under garbage collection")
            if self._agentic_ready_paths_conflict(
                str(previous_id),
                str(previous["output_dir"]),
            ):
                raise ValueError("previous ready-data publication output path is already reserved")
            slot_update = self._conn.execute(
                """
                UPDATE agentic_ready_slots
                SET active_publication_id = ?, previous_publication_id = ?,
                    publication_revision = publication_revision + 1,
                    updated_at = ?
                WHERE kb_id = ? AND profile = ?
                  AND active_publication_id = ?
                  AND previous_publication_id = ?
                """,
                (
                    previous_id,
                    active_id,
                    now,
                    kb_id,
                    normalized_profile,
                    expected_active_publication_id,
                    expected_previous_publication_id,
                ),
            )
            if slot_update.rowcount != 1:
                current = self.get_agentic_ready_publication_state(
                    kb_id=kb_id,
                    profile=normalized_profile,
                )
                current["rolled_back"] = False
                current["cas_won"] = False
                return current
            active_update = self._conn.execute(
                """
                UPDATE agentic_ready_publications
                SET status = 'previous', updated_at = ?
                WHERE publication_id = ? AND kb_id = ?
                  AND LOWER(TRIM(profile)) = ? AND status = 'active'
                """,
                (now, active_id, kb_id, normalized_profile),
            )
            if active_update.rowcount != 1:
                raise ValueError("active ready-data publication changed during rollback")
            previous_update = self._conn.execute(
                """
                UPDATE agentic_ready_publications
                SET status = 'active', published_at = ?, updated_at = ?
                WHERE publication_id = ? AND kb_id = ?
                  AND LOWER(TRIM(profile)) = ? AND status = 'previous'
                """,
                (now, now, previous_id, kb_id, normalized_profile),
            )
            if previous_update.rowcount != 1:
                raise ValueError("previous ready-data publication changed during rollback")
            self._conn.execute(
                "DELETE FROM agentic_ready_publication_gc WHERE publication_id = ?",
                (previous_id,),
            )
            self._publish_agentic_ready_manifest_row(previous)
            self.record_agentic_ready_manual_operation(
                kb_id=kb_id,
                profile=normalized_profile,
                operation_kind="rollback",
                operation_state="succeeded",
            )

        state = self.get_agentic_ready_publication_state(kb_id=kb_id, profile=normalized_profile)
        state["rolled_back"] = True
        state["cas_won"] = True
        return state

    def create_kb_index_version(
        self,
        *,
        kb_id: str,
        embedding_model: str,
        index_type: str,
        chunk_count: int,
        embedding_provider: str = "openai",
        embedding_dimension: int | None = None,
        embedding_identity_key: str = "",
        binding_snapshot_fingerprint: str = "",
        status: str = "ready",
        artifact_path: str = "",
        artifact_digest: str = "",
        chunk_ids: list[str] | None = None,
        built_at: str | None = None,
    ) -> dict[str, Any]:
        now = self._utcnow_iso()
        index_version_id = f"idxv_{uuid.uuid4().hex}"
        built_time = built_at or now
        normalized_provider = str(embedding_provider or "openai").strip().lower() or "openai"
        normalized_model = str(embedding_model or "").strip()
        normalized_dimension = (
            int(embedding_dimension) if embedding_dimension not in (None, "") else None
        )
        normalized_status = str(status or "").strip().lower()
        with self.transaction():
            previous_ready = self._conn.execute(
                """
                SELECT embedding_provider, embedding_model, embedding_dimension
                FROM kb_ready_index_state
                WHERE kb_id = ?
                """,
                (kb_id,),
            ).fetchone()
            self._conn.execute(
                """
                INSERT INTO kb_index_versions (
                    index_version_id, kb_id, embedding_provider, embedding_model,
                    embedding_dimension, embedding_identity_key,
                    binding_snapshot_fingerprint, index_type, status,
                    artifact_path, artifact_digest, chunk_count, built_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    index_version_id,
                    kb_id,
                    normalized_provider,
                    normalized_model,
                    normalized_dimension,
                    str(embedding_identity_key or ""),
                    str(binding_snapshot_fingerprint or ""),
                    index_type,
                    normalized_status,
                    artifact_path,
                    str(artifact_digest or ""),
                    int(chunk_count),
                    built_time,
                    now,
                ),
            )
            if chunk_ids is not None:
                if len(chunk_ids) != int(chunk_count):
                    raise ValueError("chunk_count must match the number of chunk_ids")
                if len(set(chunk_ids)) != len(chunk_ids):
                    raise ValueError("chunk_ids must be unique")
                for vector_ordinal, chunk_id in enumerate(chunk_ids):
                    self._conn.execute(
                        """
                        INSERT INTO kb_index_items (
                            index_version_id, chunk_id, vector_ordinal
                        )
                        VALUES (?, ?, ?)
                        """,
                        (index_version_id, chunk_id, vector_ordinal),
                    )
            if normalized_status == "ready":
                previous_embedding = (
                    (
                        str(previous_ready[0] or "openai").strip().lower() or "openai",
                        str(previous_ready[1] or "").strip(),
                        int(previous_ready[2]) if previous_ready[2] not in (None, "") else None,
                    )
                    if previous_ready
                    else None
                )
                current_embedding = (
                    normalized_provider,
                    normalized_model,
                    normalized_dimension,
                )
                reason = (
                    "embedding_index_committed"
                    if previous_embedding is not None and previous_embedding != current_embedding
                    else "index_committed"
                )
                self.mark_agentic_ready_source_event_for_kb(kb_id=kb_id, reason=reason)
                self._conn.execute(
                    """
                    INSERT INTO kb_ready_index_state (
                        kb_id, index_version_id, embedding_provider,
                        embedding_model, embedding_dimension,
                        embedding_identity_key, binding_snapshot_fingerprint,
                        artifact_path, artifact_digest, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(kb_id) DO UPDATE SET
                        index_version_id = excluded.index_version_id,
                        embedding_provider = excluded.embedding_provider,
                        embedding_model = excluded.embedding_model,
                        embedding_dimension = excluded.embedding_dimension,
                        embedding_identity_key = excluded.embedding_identity_key,
                        binding_snapshot_fingerprint = excluded.binding_snapshot_fingerprint,
                        artifact_path = excluded.artifact_path,
                        artifact_digest = excluded.artifact_digest,
                        updated_at = excluded.updated_at
                    """,
                    (
                        kb_id,
                        index_version_id,
                        normalized_provider,
                        normalized_model,
                        normalized_dimension,
                        str(embedding_identity_key or ""),
                        str(binding_snapshot_fingerprint or ""),
                        artifact_path,
                        str(artifact_digest or ""),
                        now,
                    ),
                )
        return {
            "index_version_id": index_version_id,
            "kb_id": kb_id,
            "embedding_provider": normalized_provider,
            "embedding_model": normalized_model,
            "embedding_dimension": normalized_dimension,
            "embedding_identity_key": str(embedding_identity_key or ""),
            "binding_snapshot_fingerprint": str(binding_snapshot_fingerprint or ""),
            "index_type": index_type,
            "status": normalized_status,
            "artifact_path": artifact_path,
            "artifact_digest": str(artifact_digest or ""),
            "chunk_count": int(chunk_count),
            "built_at": built_time,
            "created_at": now,
        }

    def cleanup_orphan_chunk_sets(
        self,
        *,
        older_than_days: int = 30,
        limit: int = 5000,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        days = max(1, int(older_than_days))
        max_rows = max(1, min(int(limit), 20000))
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

        rows = self._conn.execute(
            """
            SELECT s.chunk_set_id, s.file_url, s.profile_id, s.created_at, s.updated_at,
                   COALESCE((SELECT COUNT(*) FROM global_chunks g WHERE g.chunk_set_id = s.chunk_set_id), 0) AS chunk_count
            FROM file_chunk_sets s
            WHERE NOT EXISTS (
                SELECT 1 FROM kb_chunk_bindings b WHERE b.chunk_set_id = s.chunk_set_id
            )
              AND NOT EXISTS (
                SELECT 1
                FROM global_chunks g
                JOIN kb_index_items i ON i.chunk_id = g.chunk_id
                WHERE g.chunk_set_id = s.chunk_set_id
              )
            ORDER BY COALESCE(s.updated_at, s.created_at) ASC
            LIMIT ?
            """,
            (max_rows,),
        ).fetchall()

        candidates: list[dict[str, Any]] = []
        for row in rows:
            updated_at = row[4] or row[3]
            updated_dt = self._parse_iso_to_utc(updated_at)
            if not updated_dt or updated_dt >= cutoff:
                continue
            candidates.append(
                {
                    "chunk_set_id": row[0],
                    "file_url": row[1],
                    "profile_id": row[2],
                    "created_at": row[3],
                    "updated_at": row[4],
                    "chunk_count": int(row[5] or 0),
                }
            )

        total_chunks = sum(int(item.get("chunk_count") or 0) for item in candidates)
        if dry_run or not candidates:
            return {
                "older_than_days": days,
                "dry_run": bool(dry_run),
                "deleted_chunk_sets": 0,
                "deleted_chunks": 0,
                "candidates": len(candidates),
                "candidate_chunk_sets": candidates,
            }

        with self.transaction():
            for item in candidates:
                chunk_set_id = str(item["chunk_set_id"])
                self._conn.execute(
                    """
                    DELETE FROM chunk_embeddings
                    WHERE chunk_id IN (
                        SELECT chunk_id FROM global_chunks WHERE chunk_set_id = ?
                    )
                    """,
                    (chunk_set_id,),
                )
                self._conn.execute(
                    "DELETE FROM global_chunks WHERE chunk_set_id = ?", (chunk_set_id,)
                )
                self._conn.execute(
                    "DELETE FROM file_chunk_sets WHERE chunk_set_id = ?", (chunk_set_id,)
                )

        return {
            "older_than_days": days,
            "dry_run": False,
            "deleted_chunk_sets": len(candidates),
            "deleted_chunks": total_chunks,
            "candidates": len(candidates),
            "candidate_chunk_sets": candidates[:50],
        }

    def clear_local_path(self, url: str) -> None:
        """Clear the local_path for a file (for deletion tracking).

        Args:
            url: File URL
        """
        self._conn.execute("UPDATE files SET local_path = NULL WHERE url = ?", (url,))
        self._maybe_commit()

    # =========================================================================
    # User Management Methods
    # =========================================================================

    def create_user(
        self,
        email: str,
        password_hash: str,
        role: str = "registered",
        display_name: str | None = None,
    ) -> int:
        """Create a new email-based user.

        Returns the new user id.
        Raises ValueError if the email already exists.
        """
        now = self.now()
        try:
            with self.transaction():
                cur = self._conn.execute(
                    """
                    INSERT INTO users (email, password_hash, role, is_active, email_verified,
                                       display_name, created_at)
                    VALUES (?, ?, ?, 1, 0, ?, ?)
                    RETURNING id
                    """,
                    (email.lower().strip(), password_hash, role, display_name, now),
                )
                return int(cur.fetchone()[0])
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise ValueError(f"Email already registered: {email}") from exc
            raise

    def get_user_by_email(self, email: str) -> dict | None:
        """Return user record by email, or None.

        Returns the record regardless of ``is_active`` status so callers can
        provide specific error messages for disabled accounts rather than a
        generic "user not found" response.
        """
        cur = self._conn.execute(
            "SELECT * FROM users WHERE email = ?",
            (email.lower().strip(),),
        )
        row = cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row))

    def get_user_by_id(self, user_id: int) -> dict | None:
        """Return user record by id, or None."""
        cur = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row))

    def update_user_last_login(self, user_id: int) -> None:
        """Update the last_login_at timestamp."""
        self._conn.execute(
            "UPDATE users SET last_login_at = ? WHERE id = ?",
            (self.now(), user_id),
        )
        self._maybe_commit()

    def update_user_active(self, user_id: int, is_active: bool) -> bool:
        """Enable/disable a user account."""
        cur = self._conn.execute(
            "UPDATE users SET is_active = ? WHERE id = ?",
            (1 if is_active else 0, user_id),
        )
        self._maybe_commit()
        return cur.rowcount > 0

    def update_user_with_admin_protection(
        self,
        user_id: int,
        *,
        role: str | None = None,
        is_active: bool | None = None,
        operator_kind: str,
        operator_id: int | None,
        operation: str,
        ip_address: str | None = None,
    ) -> dict[str, str]:
        """Atomically change a user while retaining an active email admin.

        The caller supplies exactly one state change.  The immediate transaction
        serializes the active-admin count with the update and its audit event.
        """
        if (role is None) == (is_active is None):
            raise ValueError("Exactly one user state change is required")

        with self.transaction(immediate=True):
            self._lock_postgres_key("active-admin-count", "all")
            target = self.get_user_by_id(user_id)
            result = "success"
            reason: str | None = None

            if target is None:
                result = "not_found"
                reason = "user_not_found"
            else:
                target_is_active_admin = bool(target["is_active"]) and target["role"] == "admin"
                next_role = role if role is not None else str(target["role"])
                next_active = is_active if is_active is not None else bool(target["is_active"])
                removes_active_admin = target_is_active_admin and not (
                    next_role == "admin" and next_active
                )

                if removes_active_admin and operator_kind == "email" and operator_id == user_id:
                    result = "blocked"
                    reason = "self_protection"
                elif removes_active_admin:
                    active_admin_count = self._conn.execute(
                        "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
                    ).fetchone()[0]
                    if active_admin_count <= 1:
                        result = "blocked"
                        reason = "last_active_email_admin"

                if result == "success":
                    if role is not None:
                        self._conn.execute(
                            "UPDATE users SET role = ? WHERE id = ?", (role, user_id)
                        )
                    else:
                        self._conn.execute(
                            "UPDATE users SET is_active = ? WHERE id = ?",
                            (1 if is_active else 0, user_id),
                        )

            audit_detail = json.dumps(
                {
                    "operator": {"kind": operator_kind, "id": operator_id},
                    "target_user_id": user_id,
                    "operation": operation,
                    "result": result,
                    "reason": reason,
                    **(
                        {"old_role": str(target["role"]), "new_role": role}
                        if role is not None and target is not None
                        else {}
                    ),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            self.log_user_activity(
                operation,
                user_id=user_id,
                ip_address=ip_address,
                resource="user_management",
                detail=audit_detail,
            )
            self.log_audit_event(
                operation,
                token_id=operator_id if operator_kind == "token" else None,
                resource="user_management",
                detail=audit_detail,
                ip=ip_address,
            )
            return {"result": result, "reason": reason or ""}

    def update_user_profile(
        self,
        user_id: int,
        display_name: str | None = None,
        password_hash: str | None = None,
    ) -> bool:
        """Update a user's display name and/or password hash.

        Only the fields passed as non-None are updated.
        Returns True if the user was found.
        """
        updates: list[str] = []
        params: list = []
        if display_name is not None:
            updates.append("display_name = ?")
            params.append(display_name or None)
        if password_hash is not None:
            updates.append("password_hash = ?")
            params.append(password_hash)
        if not updates:
            # nothing to do; return True if user exists
            row = self._conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
            return row is not None
        params.append(user_id)
        cur = self._conn.execute(
            f"UPDATE users SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        self._maybe_commit()
        return cur.rowcount > 0

    def list_users(
        self,
        page: int = 1,
        per_page: int = 50,
        role: str | None = None,
        search: str | None = None,
    ) -> tuple[list[dict], int, int]:
        """Return a page of users, its filtered total, and global active admins."""
        filters: list[str] = []
        params: list[Any] = []
        if role:
            filters.append("role = ?")
            params.append(role)
        if search:
            filters.append("(LOWER(email) LIKE LOWER(?) OR LOWER(display_name) LIKE LOWER(?))")
            params.extend([f"%{search}%", f"%{search}%"])
        where = ("WHERE " + " AND ".join(filters)) if filters else ""
        total = self._conn.execute(f"SELECT COUNT(*) FROM users {where}", params).fetchone()[0]
        active_admin_count = self._conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
        ).fetchone()[0]
        offset = (page - 1) * per_page
        rows = self._conn.execute(
            f"SELECT * FROM users {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            params + [per_page, offset],
        ).fetchall()
        cur = self._conn.execute("SELECT * FROM users LIMIT 0")
        cols = [d[0] for d in cur.description]
        users = [dict(zip(cols, r)) for r in rows]
        return users, total, active_admin_count

    # -------------------------------------------------------------------------
    # Quota helpers
    # -------------------------------------------------------------------------

    def get_ai_chat_quota_used(
        self,
        quota_date: str,
        *,
        user_id: int | None = None,
        ip_address: str | None = None,
    ) -> int:
        """Return the number of AI chat queries used today for user or IP."""
        if user_id is not None:
            row = self._conn.execute(
                "SELECT ai_chat_count FROM user_quotas WHERE user_id = ? AND quota_date = ?",
                (user_id, quota_date),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT ai_chat_count FROM user_quotas WHERE ip_address = ? AND quota_date = ?",
                (ip_address, quota_date),
            ).fetchone()
        return int(row[0]) if row else 0

    def check_and_increment_ai_chat_quota(
        self,
        quota_date: str,
        limit: int,
        *,
        user_id: int | None = None,
        ip_address: str | None = None,
    ) -> tuple[bool, int]:
        """Atomically check quota and increment if under the limit.

        Returns ``(allowed, new_count)`` where ``allowed`` is True when the
        query should proceed (count was below *limit* before incrementing).
        Uses a single atomic UPDATE/INSERT so concurrent requests from the same
        user/IP cannot race past the limit.
        """
        if limit <= 0:
            # A limit of zero means the role has no AI chat access at all.
            return False, 0
        now = self.now()
        if user_id is not None:
            # Try to increment an existing row only when still under the limit.
            cur = self._conn.execute(
                """
                UPDATE user_quotas
                   SET ai_chat_count = ai_chat_count + 1,
                       updated_at    = ?
                 WHERE user_id    = ?
                   AND quota_date = ?
                   AND ai_chat_count < ?
                """,
                (now, user_id, quota_date, limit),
            )
            if cur.rowcount > 0:
                # Read back the new value (the UPDATE already succeeded).
                row = self._conn.execute(
                    "SELECT ai_chat_count FROM user_quotas WHERE user_id = ? AND quota_date = ?",
                    (user_id, quota_date),
                ).fetchone()
                self._maybe_commit()
                return True, int(row[0]) if row else 1
            # Row didn't exist yet — try to insert (first query of the day).
            # A unique index wins the first-insert race; RETURNING reports which caller won.
            inserted = self._conn.execute(
                """
                INSERT INTO user_quotas
                    (user_id, quota_date, ai_chat_count, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (user_id, quota_date, now, now),
            ).fetchone()
            if inserted is not None:
                # Insert succeeded — we are at count=1.
                self._maybe_commit()
                return True, 1
            # Another thread already inserted: re-check with atomic update.
            cur2 = self._conn.execute(
                """
                UPDATE user_quotas
                   SET ai_chat_count = ai_chat_count + 1,
                       updated_at    = ?
                 WHERE user_id    = ?
                   AND quota_date = ?
                   AND ai_chat_count < ?
                """,
                (now, user_id, quota_date, limit),
            )
            if cur2.rowcount > 0:
                row2 = self._conn.execute(
                    "SELECT ai_chat_count FROM user_quotas WHERE user_id = ? AND quota_date = ?",
                    (user_id, quota_date),
                ).fetchone()
                self._maybe_commit()
                return True, int(row2[0]) if row2 else 1
            # Already at or over limit.
            current = self._conn.execute(
                "SELECT ai_chat_count FROM user_quotas WHERE user_id = ? AND quota_date = ?",
                (user_id, quota_date),
            ).fetchone()
            self._maybe_commit()
            return False, int(current[0]) if current else limit
        else:
            # IP-address path — same logic.
            cur = self._conn.execute(
                """
                UPDATE user_quotas
                   SET ai_chat_count = ai_chat_count + 1,
                       updated_at    = ?
                 WHERE ip_address = ?
                   AND quota_date = ?
                   AND ai_chat_count < ?
                """,
                (now, ip_address, quota_date, limit),
            )
            if cur.rowcount > 0:
                row = self._conn.execute(
                    "SELECT ai_chat_count FROM user_quotas WHERE ip_address = ? AND quota_date = ?",
                    (ip_address, quota_date),
                ).fetchone()
                self._maybe_commit()
                return True, int(row[0]) if row else 1
            inserted = self._conn.execute(
                """
                INSERT INTO user_quotas
                    (ip_address, quota_date, ai_chat_count, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (ip_address, quota_date, now, now),
            ).fetchone()
            if inserted is not None:
                self._maybe_commit()
                return True, 1
            cur2 = self._conn.execute(
                """
                UPDATE user_quotas
                   SET ai_chat_count = ai_chat_count + 1,
                       updated_at    = ?
                 WHERE ip_address = ?
                   AND quota_date = ?
                   AND ai_chat_count < ?
                """,
                (now, ip_address, quota_date, limit),
            )
            if cur2.rowcount > 0:
                row2 = self._conn.execute(
                    "SELECT ai_chat_count FROM user_quotas WHERE ip_address = ? AND quota_date = ?",
                    (ip_address, quota_date),
                ).fetchone()
                self._maybe_commit()
                return True, int(row2[0]) if row2 else 1
            current = self._conn.execute(
                "SELECT ai_chat_count FROM user_quotas WHERE ip_address = ? AND quota_date = ?",
                (ip_address, quota_date),
            ).fetchone()
            self._maybe_commit()
            return False, int(current[0]) if current else limit

    def increment_ai_chat_quota(
        self,
        quota_date: str,
        *,
        user_id: int | None = None,
        ip_address: str | None = None,
    ) -> int:
        """Increment AI chat quota counter. Returns new count.

        .. deprecated::
            Use :meth:`check_and_increment_ai_chat_quota` instead.
            This method is a non-atomic read-modify-write and is unsafe under
            concurrent access. The atomic version is the only correct API.
        """
        now = self.now()
        if user_id is not None:
            existing = self._conn.execute(
                "SELECT id, ai_chat_count FROM user_quotas WHERE user_id = ? AND quota_date = ?",
                (user_id, quota_date),
            ).fetchone()
            if existing:
                new_count = existing[1] + 1
                self._conn.execute(
                    "UPDATE user_quotas SET ai_chat_count = ?, updated_at = ? WHERE id = ?",
                    (new_count, now, existing[0]),
                )
            else:
                new_count = 1
                self._conn.execute(
                    "INSERT INTO user_quotas (user_id, quota_date, ai_chat_count, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                    (user_id, quota_date, now, now),
                )
        else:
            existing = self._conn.execute(
                "SELECT id, ai_chat_count FROM user_quotas WHERE ip_address = ? AND quota_date = ?",
                (ip_address, quota_date),
            ).fetchone()
            if existing:
                new_count = existing[1] + 1
                self._conn.execute(
                    "UPDATE user_quotas SET ai_chat_count = ?, updated_at = ? WHERE id = ?",
                    (new_count, now, existing[0]),
                )
            else:
                new_count = 1
                self._conn.execute(
                    "INSERT INTO user_quotas (ip_address, quota_date, ai_chat_count, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                    (ip_address, quota_date, now, now),
                )
        self._maybe_commit()
        return new_count

    def reset_user_quota(self, user_id: int, quota_date: str | None = None) -> None:
        """Reset quota for a user, optionally only for a specific date."""
        if quota_date:
            self._conn.execute(
                "UPDATE user_quotas SET ai_chat_count = 0 WHERE user_id = ? AND quota_date = ?",
                (user_id, quota_date),
            )
        else:
            self._conn.execute(
                "UPDATE user_quotas SET ai_chat_count = 0 WHERE user_id = ?",
                (user_id,),
            )
        self._maybe_commit()

    # -------------------------------------------------------------------------
    # Activity log helpers
    # -------------------------------------------------------------------------

    def log_audit_event(
        self,
        event_type: str,
        *,
        token_id: int | None = None,
        resource: str | None = None,
        detail: str | None = None,
        ip: str | None = None,
    ) -> None:
        """Insert a security audit event without recording credential material."""
        self._conn.execute(
            """
            INSERT INTO audit_events (token_id, event_type, resource, detail, ip, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (token_id, event_type, resource, detail, ip, self.now()),
        )
        self._maybe_commit()

    def log_user_activity(
        self,
        action: str,
        *,
        user_id: int | None = None,
        ip_address: str | None = None,
        resource: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Insert a user activity log entry."""
        self._conn.execute(
            """
            INSERT INTO user_activity_logs (user_id, ip_address, action, resource, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, ip_address, action, resource, detail, self.now()),
        )
        self._maybe_commit()

    def list_user_activity(
        self,
        user_id: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """Return activity log entries, optionally filtered by user."""
        if user_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM user_activity_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (user_id, limit, offset),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM user_activity_logs ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        cur = self._conn.execute("SELECT * FROM user_activity_logs LIMIT 0")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in rows]
