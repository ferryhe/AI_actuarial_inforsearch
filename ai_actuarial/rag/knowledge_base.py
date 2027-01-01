"""
Knowledge Base Manager for RAG system.

Provides CRUD operations for knowledge bases and manages the indexing pipeline.
Integrates with the existing Storage module for metadata persistence.

Features:
- KB creation, update, deletion
- File-to-KB associations
- Smart update detection (based on markdown_updated_at)
- Incremental indexing
- Statistics and monitoring
"""

import logging
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from typing import Any, Dict, List, Optional

from ai_actuarial.ai_runtime import infer_embedding_dimension, infer_embedding_provider
from ai_actuarial.embedding_service import resolve_server_embedding_identity
from ai_actuarial.rag.config import RAGConfig
from ai_actuarial.rag.embeddings import EmbeddingGenerator
from ai_actuarial.rag.exceptions import KnowledgeBaseException
from ai_actuarial.rag.semantic_chunking import SemanticChunker

logger = logging.getLogger(__name__)


class KnowledgeBase:
    """
    Represents a single knowledge base with its configuration and state.
    """

    def __init__(
        self,
        kb_id: str,
        name: str,
        description: str = "",
        kb_mode: str = "category",  # "category" (auto-sync) or "manual" (explicit selection)
        chunk_profile_id: str = "",
        manifest_profile: str = "general",
        embedding_provider: str = "openai",
        embedding_model: str = "text-embedding-3-large",
        embedding_dimension: Optional[int] = None,
        embedding_identity_key: str = "",
        chunk_size: int = 800,
        chunk_overlap: int = 100,
        index_type: str = "Flat",
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        file_count: int = 0,
        chunk_count: int = 0,
    ):
        """Initialize knowledge base metadata."""
        self.kb_id = kb_id
        self.name = name
        self.description = description
        self.kb_mode = kb_mode
        self.chunk_profile_id = chunk_profile_id or ""
        self.manifest_profile = str(manifest_profile or "general").strip().lower() or "general"
        self.embedding_provider = str(embedding_provider or "openai").strip().lower() or "openai"
        self.embedding_model = embedding_model
        self.embedding_dimension = (
            int(embedding_dimension) if embedding_dimension not in (None, "") else None
        )
        self.embedding_identity_key = str(embedding_identity_key or "").strip()
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.index_type = index_type
        self.created_at = created_at or self._get_timestamp()
        self.updated_at = updated_at or self._get_timestamp()
        self.file_count = file_count
        self.chunk_count = chunk_count

    @staticmethod
    def _get_timestamp() -> str:
        """Get current ISO timestamp."""
        return datetime.now(timezone.utc).isoformat()


class KnowledgeBaseManager:
    """
    Manages knowledge bases and their indexing operations.

    High-priority features:
    - Incremental indexing (add files without full rebuild)
    - Smart update detection (track file changes)
    - Multi-KB support
    """

    def __init__(
        self,
        storage,
        config: Optional[RAGConfig] = None,  # ai_actuarial.storage.Storage instance
    ):
        """
        Initialize KB manager.

        Args:
            storage: Storage instance for database operations
            config: RAG configuration
        """
        self.storage = storage
        self.config = config or RAGConfig.from_config(storage=storage)

        # Ensure RAG tables exist
        self._ensure_rag_tables()

    @cached_property
    def chunker(self) -> SemanticChunker:
        """Initialize the tokenizer-backed chunker when indexing needs it."""
        return SemanticChunker(
            max_tokens=self.config.max_chunk_tokens,
            min_tokens=self.config.min_chunk_tokens,
            preserve_headers=self.config.preserve_headers,
            preserve_citations=self.config.preserve_citations,
            include_hierarchy=self.config.include_hierarchy,
        )

    @cached_property
    def embedding_generator(self) -> Optional[EmbeddingGenerator]:
        """Initialize the embedding runtime when an operation needs it."""
        try:
            return EmbeddingGenerator(self.config)
        except Exception as exc:
            logger.warning("EmbeddingGenerator init failed: %s", exc)
            return None

    def _ensure_rag_tables(self) -> None:
        """Create RAG-specific tables if they don't exist."""
        conn = self.storage._conn

        def ensure_columns(table: str, columns: dict[str, str]) -> None:
            if getattr(self.storage, "_schema_only", False):
                existing = {
                    row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
            else:
                existing = conn.table_columns(table)
            for name, definition in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

        # rag_knowledge_bases table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rag_knowledge_bases (
                kb_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                kb_mode TEXT DEFAULT 'category',
                chunk_profile_id TEXT,
                manifest_profile TEXT DEFAULT 'general',
                embedding_provider TEXT DEFAULT 'openai',
                embedding_model TEXT NOT NULL,
                embedding_dimension INTEGER,
                embedding_identity_key TEXT NOT NULL DEFAULT '',
                chunk_size INTEGER NOT NULL,
                chunk_overlap INTEGER NOT NULL,
                index_type TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                file_count INTEGER DEFAULT 0,
                chunk_count INTEGER DEFAULT 0,
                index_dirty_at TEXT,
                index_path TEXT,
                metadata_path TEXT
            )
        """)
        ensure_columns(
            "rag_knowledge_bases",
            {
                "description": "TEXT DEFAULT ''",
                "kb_mode": "TEXT DEFAULT 'category'",
                "chunk_profile_id": "TEXT",
                "manifest_profile": "TEXT DEFAULT 'general'",
                "embedding_provider": "TEXT NOT NULL DEFAULT 'openai'",
                "embedding_model": "TEXT NOT NULL DEFAULT 'text-embedding-3-large'",
                "embedding_dimension": "INTEGER",
                "embedding_identity_key": "TEXT NOT NULL DEFAULT ''",
                "chunk_size": "INTEGER NOT NULL DEFAULT 800",
                "chunk_overlap": "INTEGER NOT NULL DEFAULT 100",
                "index_type": "TEXT NOT NULL DEFAULT 'Flat'",
                "created_at": "TEXT",
                "updated_at": "TEXT",
                "file_count": "INTEGER DEFAULT 0",
                "chunk_count": "INTEGER DEFAULT 0",
                "index_dirty_at": "TEXT",
                "index_path": "TEXT",
                "metadata_path": "TEXT",
            },
        )

        # rag_kb_files table (tracks which files are in which KBs)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rag_kb_files (
                kb_id TEXT NOT NULL,
                file_url TEXT NOT NULL,
                added_at TEXT NOT NULL,
                chunk_count INTEGER DEFAULT 0,
                indexed_at TEXT,
                PRIMARY KEY (kb_id, file_url),
                FOREIGN KEY (kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE,
                FOREIGN KEY (file_url) REFERENCES files(url) ON DELETE CASCADE
            )
        """)
        ensure_columns(
            "rag_kb_files",
            {
                "chunk_count": "INTEGER DEFAULT 0",
                "indexed_at": "TEXT",
            },
        )

        rows = conn.execute("""
            SELECT kb_id, embedding_provider, embedding_model, embedding_dimension
            FROM rag_knowledge_bases
            """).fetchall()
        for row in rows:
            kb_id, provider, model, dimension = row
            resolved_provider = (
                str(provider or "").strip().lower()
                or infer_embedding_provider(model, fallback=self.config.embedding_provider)
                or "openai"
            )
            resolved_dimension = (
                int(dimension) if dimension not in (None, "") else infer_embedding_dimension(model)
            )
            if (
                resolved_provider != str(provider or "").strip().lower()
                or resolved_dimension != dimension
            ):
                conn.execute(
                    """
                    UPDATE rag_knowledge_bases
                    SET embedding_provider = ?, embedding_dimension = ?
                    WHERE kb_id = ?
                    """,
                    (resolved_provider, resolved_dimension, kb_id),
                )

        # rag_chunks table (for debugging and granular tracking)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rag_chunks (
                chunk_id TEXT PRIMARY KEY,
                kb_id TEXT NOT NULL,
                file_url TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                content TEXT NOT NULL,
                token_count INTEGER NOT NULL,
                section_hierarchy TEXT,
                embedding_hash TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE,
                FOREIGN KEY (file_url) REFERENCES files(url) ON DELETE CASCADE
            )
        """)
        ensure_columns(
            "rag_chunks",
            {
                "section_hierarchy": "TEXT",
                "embedding_hash": "TEXT",
            },
        )

        # Create indices for performance
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_rag_kb_files_kb_id 
            ON rag_kb_files(kb_id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_rag_chunks_kb_file 
            ON rag_chunks(kb_id, file_url)
        """)

        # Add RAG columns to catalog_items if not present
        try:
            conn.execute("SELECT rag_indexed FROM catalog_items LIMIT 1")
        except Exception:
            conn.execute("""
                ALTER TABLE catalog_items 
                ADD COLUMN rag_indexed INTEGER DEFAULT 0
            """)

        try:
            conn.execute("SELECT rag_indexed_at FROM catalog_items LIMIT 1")
        except Exception:
            conn.execute("""
                ALTER TABLE catalog_items 
                ADD COLUMN rag_indexed_at TEXT
            """)

        try:
            conn.execute("SELECT rag_chunk_count FROM catalog_items LIMIT 1")
        except Exception:
            conn.execute("""
                ALTER TABLE catalog_items 
                ADD COLUMN rag_chunk_count INTEGER DEFAULT 0
            """)

        self.storage._maybe_commit()

    # ==================== KB CRUD Operations ====================

    def create_kb(
        self,
        kb_id: str,
        name: str,
        description: str = "",
        kb_mode: str = "category",
        chunk_profile_id: str = "",
        manifest_profile: str = "general",
        embedding_model: Optional[str] = None,
        embedding_provider: Optional[str] = None,
        embedding_dimension: Optional[int] = None,
        embedding_identity_key: str = "",
        chunk_size: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
        index_type: Optional[str] = None,
    ) -> KnowledgeBase:
        """
        Create a new knowledge base.

        Args:
            kb_id: Unique identifier for KB
            name: Human-readable name
            description: Optional description
            kb_mode: "category" (auto-sync) or "manual" (explicit selection)
            chunk_profile_id: Chunk profile selected for this KB composition
            manifest_profile: Agentic ready-data manifest profile selected for this KB
            embedding_model: Embedding model to use
            chunk_size: Max tokens per chunk
            chunk_overlap: Overlap between chunks
            index_type: FAISS index type

        Returns:
            Created KnowledgeBase instance

        Raises:
            KnowledgeBaseException: If KB already exists or creation fails
        """
        # Check if KB already exists
        existing = self.get_kb(kb_id)
        if existing:
            raise KnowledgeBaseException(f"Knowledge base '{kb_id}' already exists")

        current_embedding = self.get_current_embedding_metadata()
        if not str(embedding_identity_key or "").strip():
            current_identity = resolve_server_embedding_identity(self.storage)
            embedding_provider = current_identity.provider
            embedding_model = current_identity.model
            embedding_dimension = current_identity.dimension
            embedding_identity_key = current_identity.embedding_identity_key

        # Create KB object with defaults from config
        kb = KnowledgeBase(
            kb_id=kb_id,
            name=name,
            description=description,
            kb_mode=kb_mode,
            chunk_profile_id=chunk_profile_id,
            manifest_profile=manifest_profile,
            embedding_provider=embedding_provider or current_embedding["provider"],
            embedding_model=embedding_model or current_embedding["model"],
            embedding_dimension=(
                embedding_dimension
                if embedding_dimension not in (None, "")
                else current_embedding["dimension"]
            ),
            embedding_identity_key=embedding_identity_key,
            chunk_size=chunk_size if chunk_size is not None else self.config.max_chunk_tokens,
            chunk_overlap=chunk_overlap if chunk_overlap is not None else 100,
            index_type=index_type or self.config.index_type,
        )

        # Create storage directories
        kb_dir = Path(self.config.data_dir) / kb_id
        kb_dir.mkdir(parents=True, exist_ok=True)

        # Store in database
        conn = self.storage._conn
        conn.execute(
            """
            INSERT INTO rag_knowledge_bases 
            (kb_id, name, description, kb_mode, chunk_profile_id, manifest_profile, embedding_provider, embedding_model, embedding_dimension, embedding_identity_key, chunk_size, chunk_overlap,
             index_type, created_at, updated_at, file_count, chunk_count, index_dirty_at,
             index_path, metadata_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                kb.kb_id,
                kb.name,
                kb.description,
                kb.kb_mode,
                kb.chunk_profile_id,
                kb.manifest_profile,
                kb.embedding_provider,
                kb.embedding_model,
                kb.embedding_dimension,
                kb.embedding_identity_key,
                kb.chunk_size,
                kb.chunk_overlap,
                kb.index_type,
                kb.created_at,
                kb.updated_at,
                kb.file_count,
                kb.chunk_count,
                None,
                str(kb_dir / "index.faiss"),
                str(kb_dir / "index.meta.pkl"),
            ),
        )
        conn.execute(
            """
            DELETE FROM kb_index_items
            WHERE index_version_id IN (
                SELECT index_version_id FROM kb_index_versions WHERE kb_id = ?
            )
            """,
            (kb_id,),
        )
        conn.execute("DELETE FROM kb_index_versions WHERE kb_id = ?", (kb_id,))
        conn.execute("DELETE FROM kb_ready_index_state WHERE kb_id = ?", (kb_id,))
        self.storage._maybe_commit()

        return kb

    def get_kb(self, kb_id: str) -> Optional[KnowledgeBase]:
        """Get knowledge base by ID."""
        conn = self.storage._conn
        cursor = conn.execute(
            """
            SELECT kb_id, name, description, kb_mode, chunk_profile_id, manifest_profile, embedding_provider, embedding_model, embedding_dimension, embedding_identity_key, chunk_size, chunk_overlap,
                   index_type, created_at, updated_at, file_count, chunk_count
            FROM rag_knowledge_bases
            WHERE kb_id = ?
        """,
            (kb_id,),
        )

        row = cursor.fetchone()
        if not row:
            return None

        return KnowledgeBase(
            kb_id=row[0],
            name=row[1],
            description=row[2],
            kb_mode=row[3] or "category",  # Default to "category" for existing KBs
            chunk_profile_id=row[4] or "",
            manifest_profile=row[5] or "general",
            embedding_provider=row[6]
            or infer_embedding_provider(row[7], fallback=self.config.embedding_provider)
            or "openai",
            embedding_model=row[7],
            embedding_dimension=(
                row[8] if row[8] not in (None, "") else infer_embedding_dimension(row[7])
            ),
            embedding_identity_key=row[9] or "",
            chunk_size=row[10],
            chunk_overlap=row[11],
            index_type=row[12],
            created_at=row[13],
            updated_at=row[14],
            file_count=row[15],
            chunk_count=row[16],
        )

    def list_kbs(self) -> List[KnowledgeBase]:
        """List all knowledge bases."""
        conn = self.storage._conn
        cursor = conn.execute("""
            SELECT kb_id, name, description, kb_mode, chunk_profile_id, manifest_profile, embedding_provider, embedding_model, embedding_dimension, embedding_identity_key, chunk_size, chunk_overlap,
                   index_type, created_at, updated_at, file_count, chunk_count
            FROM rag_knowledge_bases
            ORDER BY created_at DESC
        """)

        kbs = []
        for row in cursor.fetchall():
            kbs.append(
                KnowledgeBase(
                    kb_id=row[0],
                    name=row[1],
                    description=row[2],
                    kb_mode=row[3] or "category",  # Default to "category" for existing KBs
                    chunk_profile_id=row[4] or "",
                    manifest_profile=row[5] or "general",
                    embedding_provider=row[6]
                    or infer_embedding_provider(row[7], fallback=self.config.embedding_provider)
                    or "openai",
                    embedding_model=row[7],
                    embedding_dimension=(
                        row[8] if row[8] not in (None, "") else infer_embedding_dimension(row[7])
                    ),
                    embedding_identity_key=row[9] or "",
                    chunk_size=row[10],
                    chunk_overlap=row[11],
                    index_type=row[12],
                    created_at=row[13],
                    updated_at=row[14],
                    file_count=row[15],
                    chunk_count=row[16],
                )
            )

        return kbs

    def update_kb(
        self,
        kb_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        manifest_profile: Optional[str] = None,
        chunk_profile_id: Optional[str] = None,
        embedding_provider: Optional[str] = None,
        embedding_model: Optional[str] = None,
        embedding_dimension: Optional[int] = None,
        embedding_identity_key: Optional[str] = None,
    ) -> bool:
        """Update knowledge base metadata."""
        kb = self.get_kb(kb_id)
        if not kb:
            raise KnowledgeBaseException(f"Knowledge base '{kb_id}' not found")

        updates = []
        params = []

        if name is not None:
            updates.append("name = ?")
            params.append(name)

        if description is not None:
            updates.append("description = ?")
            params.append(description)

        if manifest_profile is not None:
            updates.append("manifest_profile = ?")
            params.append(str(manifest_profile or "general").strip().lower() or "general")

        if chunk_profile_id is not None:
            updates.append("chunk_profile_id = ?")
            params.append(str(chunk_profile_id or "").strip())

        for column, value in (
            ("embedding_provider", embedding_provider),
            ("embedding_model", embedding_model),
            ("embedding_dimension", embedding_dimension),
            ("embedding_identity_key", embedding_identity_key),
        ):
            if value is not None:
                updates.append(f"{column} = ?")
                params.append(value)

        if not updates:
            return False

        updates.append("updated_at = ?")
        params.append(KnowledgeBase._get_timestamp())
        params.append(kb_id)

        conn = self.storage._conn
        conn.execute(
            f"""
            UPDATE rag_knowledge_bases 
            SET {", ".join(updates)}
            WHERE kb_id = ?
        """,
            params,
        )
        self.storage._maybe_commit()

        return True

    def get_current_embedding_metadata(self) -> Dict[str, Any]:
        """Return the runtime embedding metadata that new indexes should use."""
        provider = str(self.config.embedding_provider or "openai").strip().lower() or "openai"
        model = (
            str(self.config.embedding_model or "text-embedding-3-large").strip()
            or "text-embedding-3-large"
        )
        dimension = infer_embedding_dimension(model)
        if self.embedding_generator is not None:
            provider = (
                str(self.embedding_generator.provider or provider).strip().lower() or provider
            )
            try:
                dimension = self.embedding_generator.get_embedding_dimension()
            except Exception:
                logger.warning(
                    "Failed to determine embedding dimension from generator; using inferred value",
                    exc_info=True,
                )
        return {
            "provider": provider,
            "model": model,
            "dimension": dimension,
        }

    def sync_kb_embedding_metadata(self, kb_id: str) -> Dict[str, Any]:
        """Persist the currently configured embedding runtime onto a KB row."""
        metadata = self.get_current_embedding_metadata()
        timestamp = KnowledgeBase._get_timestamp()
        self.storage._conn.execute(
            """
            UPDATE rag_knowledge_bases
            SET embedding_provider = ?, embedding_model = ?, embedding_dimension = ?, updated_at = ?
            WHERE kb_id = ?
            """,
            (
                metadata["provider"],
                metadata["model"],
                metadata["dimension"],
                timestamp,
                kb_id,
            ),
        )
        self.storage._maybe_commit()
        return metadata

    def delete_kb(self, kb_id: str) -> bool:
        """
        Delete a knowledge base.

        Removes KB metadata, file associations, chunks, and index files.
        """
        kb = self.get_kb(kb_id)
        if not kb:
            return False
        if self.storage._tx_depth:
            raise KnowledgeBaseException(
                "Knowledge base deletion cannot run inside an active database transaction"
            )

        conn = self.storage._conn

        # Delete durable index identity alongside KB-owned rows so a later KB
        # with the same identifier starts with no inherited ready-index tuple.
        with self.storage.transaction(immediate=True):
            conn.execute("DELETE FROM kb_ready_index_state WHERE kb_id = ?", (kb_id,))
            conn.execute("DELETE FROM kb_index_versions WHERE kb_id = ?", (kb_id,))
            # Deleting the KB cascades to rag_kb_files, rag_chunks, and ready-data state.
            conn.execute("DELETE FROM rag_knowledge_bases WHERE kb_id = ?", (kb_id,))

        # Delete index files
        kb_dir = Path(self.config.data_dir) / kb_id
        if kb_dir.exists():
            import shutil

            shutil.rmtree(kb_dir)

        return True

    # ==================== File Association Operations ====================

    def add_files_to_kb(self, kb_id: str, file_urls: List[str]) -> Dict[str, Any]:
        """
        Add files to knowledge base (marks for indexing, doesn't index yet).

        Args:
            kb_id: Knowledge base ID
            file_urls: List of file URLs to add

        Returns:
            Dict with added_count and skipped_count
        """
        kb = self.get_kb(kb_id)
        if not kb:
            raise KnowledgeBaseException(f"Knowledge base '{kb_id}' not found")

        conn = self.storage._conn
        added_count = 0
        skipped_count = 0
        timestamp = KnowledgeBase._get_timestamp()

        with self.storage.transaction(immediate=True):
            for file_url in file_urls:
                # Check if already in KB
                cursor = conn.execute(
                    """
                    SELECT 1 FROM rag_kb_files
                    WHERE kb_id = ? AND file_url = ?
                """,
                    (kb_id, file_url),
                )

                if cursor.fetchone():
                    skipped_count += 1
                    continue

                # Add to KB
                conn.execute(
                    """
                    INSERT INTO rag_kb_files (kb_id, file_url, added_at)
                    VALUES (?, ?, ?)
                """,
                    (kb_id, file_url, timestamp),
                )
                added_count += 1

            # Update file count
            conn.execute(
                """
                UPDATE rag_knowledge_bases
                SET file_count = (
                    SELECT COUNT(*) FROM rag_kb_files WHERE kb_id = ?
                ),
                updated_at = ?,
                index_dirty_at = CASE WHEN ? > 0 THEN ? ELSE index_dirty_at END
                WHERE kb_id = ?
            """,
                (kb_id, timestamp, added_count, timestamp, kb_id),
            )

            if added_count > 0:
                self.storage.mark_agentic_ready_source_event_for_kb(
                    kb_id=kb_id,
                    reason="membership_added",
                )

        return {
            "added_count": added_count,
            "skipped_count": skipped_count,
            "total_files": kb.file_count + added_count,
        }

    def remove_files_from_kb(self, kb_id: str, file_urls: List[str]) -> int:
        """Remove files from knowledge base."""
        kb = self.get_kb(kb_id)
        if not kb:
            raise KnowledgeBaseException(f"Knowledge base '{kb_id}' not found")

        conn = self.storage._conn
        removed_count = 0
        removed_file_urls: list[str] = []

        with self.storage.transaction(immediate=True):
            for file_url in file_urls:
                cursor = conn.execute(
                    """
                    DELETE FROM rag_kb_files
                    WHERE kb_id = ? AND file_url = ?
                """,
                    (kb_id, file_url),
                )
                if cursor.rowcount > 0:
                    removed_count += cursor.rowcount
                    removed_file_urls.append(file_url)
                    conn.execute(
                        "DELETE FROM kb_chunk_bindings WHERE kb_id = ? AND file_url = ?",
                        (kb_id, file_url),
                    )

            if removed_count > 0:
                timestamp = KnowledgeBase._get_timestamp()
                conn.execute(
                    """
                    UPDATE rag_knowledge_bases
                    SET file_count = (
                        SELECT COUNT(*) FROM rag_kb_files WHERE kb_id = ?
                    ),
                    chunk_count = (
                        SELECT COUNT(*) FROM rag_chunks WHERE kb_id = ?
                    ),
                    updated_at = ?,
                    index_dirty_at = ?
                    WHERE kb_id = ?
                """,
                    (kb_id, kb_id, timestamp, timestamp, kb_id),
                )
                self.storage.mark_agentic_ready_source_event_for_kb(
                    kb_id=kb_id,
                    reason="membership_removed",
                )

        return removed_count

    def get_kb_files(self, kb_id: str) -> List[Dict[str, Any]]:
        """Get all files in a knowledge base."""
        conn = self.storage._conn
        cursor = conn.execute(
            """
            SELECT kf.file_url, kf.added_at, kf.chunk_count, kf.indexed_at,
                   f.title, f.source_site, c.markdown_updated_at, c.category
            FROM rag_kb_files kf
            JOIN files f ON kf.file_url = f.url
            LEFT JOIN catalog_items c ON kf.file_url = c.file_url
            WHERE kf.kb_id = ?
            ORDER BY kf.added_at DESC
        """,
            (kb_id,),
        )

        files = []
        for row in cursor.fetchall():
            files.append(
                {
                    "file_url": row[0],
                    "added_at": row[1],
                    "chunk_count": row[2],
                    "indexed_at": row[3],
                    "title": row[4],
                    "source_site": row[5],
                    "markdown_updated_at": row[6],
                    "category": row[7],
                    "needs_reindex": row[6] and row[3] and row[6] > row[3],
                }
            )

        for file in files:
            projected = self.storage._project_source(
                {"url": file["file_url"], "source_site": file["source_site"]}
            )
            file.update(
                {
                    key: projected[key]
                    for key in ("source_key", "source_name_zh", "source_name_en")
                    if key in projected
                }
            )
        return files

    def get_files_needing_index(self, kb_id: str) -> List[str]:
        """
        Get files that need indexing (new or updated).

        Smart update detection: files are flagged for reindex if:
        - Not yet indexed (indexed_at is NULL)
        - Markdown has been updated after last index (markdown_updated_at > indexed_at)
        """
        conn = self.storage._conn
        cursor = conn.execute(
            """
            SELECT kf.file_url
            FROM rag_kb_files kf
            LEFT JOIN catalog_items c ON kf.file_url = c.file_url
            WHERE kf.kb_id = ?
            AND (
                kf.indexed_at IS NULL
                OR (c.markdown_updated_at IS NOT NULL 
                    AND c.markdown_updated_at > kf.indexed_at)
            )
        """,
            (kb_id,),
        )

        return [row[0] for row in cursor.fetchall()]

    def get_kb_stats(self, kb_id: str) -> Dict[str, Any]:
        """Get statistics for a knowledge base."""
        kb = self.get_kb(kb_id)
        if not kb:
            raise KnowledgeBaseException(f"Knowledge base '{kb_id}' not found")

        conn = self.storage._conn

        # Count files needing index
        cursor = conn.execute(
            """
            SELECT COUNT(*)
            FROM rag_kb_files kf
            LEFT JOIN catalog_items c ON kf.file_url = c.file_url
            WHERE kf.kb_id = ?
            AND (
                kf.indexed_at IS NULL
                OR (c.markdown_updated_at IS NOT NULL 
                    AND c.markdown_updated_at > kf.indexed_at)
            )
        """,
            (kb_id,),
        )
        pending_count = cursor.fetchone()[0]

        # Count indexed files
        cursor = conn.execute(
            """
            SELECT COUNT(*)
            FROM rag_kb_files
            WHERE kb_id = ? AND indexed_at IS NOT NULL
        """,
            (kb_id,),
        )
        indexed_count = cursor.fetchone()[0]

        return {
            "kb_id": kb.kb_id,
            "name": kb.name,
            "total_files": kb.file_count,
            "indexed_files": indexed_count,
            "pending_files": pending_count,
            "total_chunks": kb.chunk_count,
            "created_at": kb.created_at,
            "updated_at": kb.updated_at,
            "embedding_provider": kb.embedding_provider,
            "embedding_model": kb.embedding_model,
            "embedding_dimension": kb.embedding_dimension,
            "chunk_size": kb.chunk_size,
            "index_type": kb.index_type,
        }

    def link_kb_to_categories(self, kb_id: str, categories: List[str], auto_sync: bool = True):
        """
        Link a KB to one or more categories for automatic file discovery.

        Args:
            kb_id: Knowledge base ID
            categories: List of category names
            auto_sync: Whether to auto-add files from these categories
        """
        # Ensure category mapping table exists
        self._ensure_category_mapping_table()

        timestamp = KnowledgeBase._get_timestamp()
        for category in categories:
            self.storage._conn.execute(
                """
                INSERT INTO rag_kb_category_mappings
                (kb_id, category, auto_sync, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(kb_id, category) DO UPDATE SET
                    auto_sync = EXCLUDED.auto_sync,
                    created_at = EXCLUDED.created_at
            """,
                (kb_id, category, 1 if auto_sync else 0, timestamp),
            )

        self.storage._maybe_commit()

        # If auto_sync enabled, automatically add all matching files
        if auto_sync:
            self._sync_category_files(kb_id, categories)

    def _files_for_categories(self, categories: List[str]) -> List[str]:
        """Return distinct file URLs matching any of the given categories."""
        category_conditions = []
        params = []
        for cat in categories:
            category_conditions.append(
                "(ci.category = ? OR ci.category LIKE ? OR ci.category LIKE ? OR ci.category LIKE ?)"
            )
            params.extend([cat, f"{cat};%", f"%; {cat}", f"%; {cat};%"])
        placeholders = " OR ".join(category_conditions)
        cursor = self.storage._conn.execute(
            f"""
            SELECT DISTINCT ci.file_url
            FROM catalog_items ci
            WHERE ({placeholders})
            AND ci.status = 'ok'
            AND ci.markdown_content IS NOT NULL
            AND ci.markdown_content != ''
        """,
            params,
        )
        return [row[0] for row in cursor.fetchall()]

    def sync_category_files(
        self, kb_id: str, categories: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        Automatically reconcile KB membership against its mapped categories.

        Args:
            kb_id: Knowledge base ID
            categories: List of category names. Uses the KB's mapped categories when omitted.
        """
        if categories is None:
            categories = self.get_kb_categories(kb_id)
        categories = [
            str(category or "").strip() for category in categories if str(category or "").strip()
        ]

        # The removal expectation must cover the KB's complete mapped category
        # set, not just the caller-supplied subset: link_kb_to_categories
        # (auto_sync) passes only the newly-added categories, and removing
        # against that subset would evict members belonging to other
        # already-linked categories. Normalize the mapped set the same way as
        # the caller-supplied categories, since link_kb_to_categories stores
        # raw input and surrounding whitespace must not make the removal
        # expectation diverge from catalog_items.category.
        mapped_categories = [
            str(category or "").strip()
            for category in self.get_kb_categories(kb_id)
            if str(category or "").strip()
        ]
        removal_categories = mapped_categories or categories

        # No early return on empty categories: with zero mapped categories the
        # expected set is empty, so any remaining members are stale and must be
        # removed (e.g. after the admin "remove" action unlinked every category).
        file_urls = self._files_for_categories(categories) if categories else []
        removal_expected = (
            set(self._files_for_categories(removal_categories)) if removal_categories else set()
        )

        before_urls = {
            str(row.get("file_url") or "").strip()
            for row in self.get_kb_files(kb_id)
            if str(row.get("file_url") or "").strip()
        }
        added_file_urls = [file_url for file_url in file_urls if file_url not in before_urls]
        removed_file_urls = sorted(
            file_url for file_url in before_urls if file_url not in removal_expected
        )

        # Add to KB (silently skip if already added)
        add_result = {"added_count": 0, "skipped_count": 0}
        if file_urls:
            add_result = self.add_files_to_kb(kb_id, file_urls)

        removed_count = 0
        if removed_file_urls:
            removed_count = self.remove_files_from_kb(kb_id, removed_file_urls)

        return {
            "kb_id": kb_id,
            "categories": categories,
            "file_urls": file_urls,
            "added_file_urls": added_file_urls,
            "removed_file_urls": removed_file_urls,
            "added_count": int(add_result.get("added_count") or 0),
            "removed_count": int(removed_count),
            "skipped_count": int(add_result.get("skipped_count") or 0),
            "total_files": len(before_urls) + len(added_file_urls) - removed_count,
        }

    def _sync_category_files(self, kb_id: str, categories: List[str]):
        self.sync_category_files(kb_id, categories)

    def sync_all_files(self, kb_id: str, profile_id: str = "") -> Dict[str, Any]:
        """Add all eligible markdown files to a KB, optionally constrained to a ready chunk profile."""
        profile_id = str(profile_id or "").strip()
        profile_filter = ""
        params: list[Any] = []
        if profile_id:
            profile_filter = """
                AND EXISTS (
                    SELECT 1
                    FROM file_chunk_sets s
                    WHERE s.file_url = f.url
                      AND s.profile_id = ?
                      AND s.status = 'ready'
                      AND COALESCE(s.chunk_count, 0) > 0
                )
            """
            params.append(profile_id)

        cursor = self.storage._conn.execute(
            f"""
            SELECT f.url
            FROM files f
            JOIN catalog_items c ON c.file_url = f.url
            WHERE f.deleted_at IS NULL
              AND c.status = 'ok'
              AND c.markdown_content IS NOT NULL
              AND c.markdown_content != ''
              {profile_filter}
            GROUP BY f.id, f.url, f.last_seen
            ORDER BY f.last_seen DESC, f.id DESC
            """,
            params,
        )
        file_urls = [row[0] for row in cursor.fetchall()]
        expected_urls = set(file_urls)
        before_urls = {
            str(row.get("file_url") or "").strip()
            for row in self.get_kb_files(kb_id)
            if str(row.get("file_url") or "").strip()
        }
        added_file_urls = [file_url for file_url in file_urls if file_url not in before_urls]
        removed_file_urls = sorted(
            file_url for file_url in before_urls if file_url not in expected_urls
        )

        add_result = {"added_count": 0, "skipped_count": 0}
        if file_urls:
            add_result = self.add_files_to_kb(kb_id, file_urls)

        removed_count = 0
        if removed_file_urls:
            removed_count = self.remove_files_from_kb(kb_id, removed_file_urls)

        return {
            "kb_id": kb_id,
            "profile_id": profile_id,
            "file_urls": file_urls,
            "added_file_urls": added_file_urls,
            "removed_file_urls": removed_file_urls,
            "added_count": int(add_result.get("added_count") or 0),
            "removed_count": int(removed_count),
            "skipped_count": int(add_result.get("skipped_count") or 0),
            "total_files": len(before_urls) + len(added_file_urls) - removed_count,
        }

    def get_kb_categories(self, kb_id: str) -> List[str]:
        """
        Get categories linked to a KB.

        Args:
            kb_id: Knowledge base ID

        Returns:
            List of category names
        """
        self._ensure_category_mapping_table()
        cursor = self.storage._conn.execute(
            """
            SELECT category FROM rag_kb_category_mappings
            WHERE kb_id = ?
            ORDER BY category
        """,
            (kb_id,),
        )
        return [row[0] for row in cursor.fetchall()]

    def get_category_kbs(self, category: str) -> List[str]:
        """
        Get KBs linked to a category.

        Args:
            category: Category name

        Returns:
            List of KB IDs
        """
        self._ensure_category_mapping_table()
        cursor = self.storage._conn.execute(
            """
            SELECT kb_id FROM rag_kb_category_mappings
            WHERE category = ?
            ORDER BY kb_id
        """,
            (category,),
        )
        return [row[0] for row in cursor.fetchall()]

    def get_unmapped_categories(self) -> List[Dict[str, Any]]:
        """
        Get categories that have files but no associated KB.

        Returns:
            List of dicts with category name and file count
        """
        self._ensure_category_mapping_table()

        # Get all categories from catalog
        all_categories = self.storage.get_unique_categories()

        # Get categories with KB mappings
        cursor = self.storage._conn.execute("""
            SELECT DISTINCT category FROM rag_kb_category_mappings
        """)
        mapped_categories = {row[0] for row in cursor.fetchall()}

        # Find unmapped
        unmapped = []
        for cat in all_categories:
            if cat not in mapped_categories:
                # Get file count for this category
                cursor = self.storage._conn.execute(
                    """
                    SELECT COUNT(DISTINCT file_url)
                    FROM catalog_items
                    WHERE category = ? OR category LIKE ? OR category LIKE ? OR category LIKE ?
                """,
                    (cat, f"{cat};%", f"%; {cat}", f"%; {cat};%"),
                )

                file_count = cursor.fetchone()[0]
                unmapped.append({"category": cat, "file_count": file_count})

        return sorted(unmapped, key=lambda x: x["file_count"], reverse=True)

    def _ensure_category_mapping_table(self):
        """Initialize category-to-KB mapping table."""
        self.storage._conn.execute("""
            CREATE TABLE IF NOT EXISTS rag_kb_category_mappings (
                kb_id TEXT NOT NULL,
                category TEXT NOT NULL,
                auto_sync INTEGER DEFAULT 1,
                created_at TEXT,
                PRIMARY KEY (kb_id, category),
                FOREIGN KEY (kb_id) REFERENCES rag_knowledge_bases(kb_id) ON DELETE CASCADE
            )
        """)
        self.storage._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_rag_kb_category_kb 
            ON rag_kb_category_mappings(kb_id)
        """)
        self.storage._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_rag_kb_category_cat 
            ON rag_kb_category_mappings(category)
        """)
        self.storage._maybe_commit()
