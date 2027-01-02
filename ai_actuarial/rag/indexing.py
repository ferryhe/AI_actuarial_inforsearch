"""
Indexing pipeline for RAG system.

End-to-end pipeline: markdown → chunks → embeddings → FAISS index

Features:
- Batch processing for efficiency
- Progress tracking and logging
- Error handling and recovery
- Incremental indexing support
"""

import hashlib
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np

from ai_actuarial.rag.exceptions import RAGException
from ai_actuarial.rag.knowledge_base import KnowledgeBase, KnowledgeBaseManager
from ai_actuarial.rag.semantic_chunking import Chunk
from ai_actuarial.rag.vector_store import VectorStore

logger = logging.getLogger(__name__)


class IndexingPipeline:
    """
    Orchestrates the indexing process from markdown to FAISS.

    Pipeline steps:
    1. Load markdown content from storage
    2. Chunk markdown using semantic chunking
    3. Generate embeddings for chunks
    4. Add vectors to FAISS index (incremental)
    5. Update metadata and tracking
    """

    def __init__(
        self,
        kb_manager: KnowledgeBaseManager,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        stop_check: Optional[Callable[[], bool]] = None,
    ):
        """
        Initialize indexing pipeline.

        Args:
            kb_manager: KnowledgeBaseManager instance
            progress_callback: Optional callback for progress updates
                              Signature: (message: str, current: int, total: int)
        """
        self.kb_manager = kb_manager
        self.storage = kb_manager.storage
        self.config = kb_manager.config
        self.progress_callback = progress_callback
        self.stop_check = stop_check

        # Components
        self.chunker = kb_manager.chunker
        self.embedding_generator = kb_manager.embedding_generator

    def index_files(
        self, kb_id: str, file_urls: List[str], force_reindex: bool = False
    ) -> Dict[str, Any]:
        """
        Index files into a knowledge base.

        Args:
            kb_id: Knowledge base ID
            file_urls: List of file URLs to index
            force_reindex: Whether to reindex files that are already indexed

        Returns:
            Dict with indexing statistics
        """
        kb = self.kb_manager.get_kb(kb_id)
        if not kb:
            raise RAGException(f"Knowledge base '{kb_id}' not found")
        current_embedding = self.kb_manager.get_current_embedding_metadata()
        if not force_reindex:
            self._ensure_incremental_embedding_compatible(kb_id, kb, current_embedding)
        self.kb_manager.sync_kb_embedding_metadata(kb_id)
        kb = self.kb_manager.get_kb(kb_id)
        if not kb:
            raise RAGException(f"Knowledge base '{kb_id}' not found")

        if force_reindex:
            file_urls = self._force_reindex_file_urls(kb_id, file_urls)

        stats = {
            "total_files": len(file_urls),
            "indexed_files": 0,
            "skipped_files": 0,
            "error_files": 0,
            "total_chunks": 0,
            "errors": [],
            "stopped": False,
        }

        self._log_progress(f"Starting indexing for KB '{kb.name}'", 0, len(file_urls))

        if self.stop_check and self.stop_check():
            stats["stopped"] = True
            self._log_progress(
                f"Stop requested for KB '{kb.name}' before indexing started",
                0,
                len(file_urls),
            )
            return stats

        # Load or create vector store
        kb_dir = Path(self.config.data_dir) / kb_id
        index_path = kb_dir / "index.faiss"

        # Get embedding dimension
        embedding_dim = self.embedding_generator.get_embedding_dimension()

        # If force_reindex is requested, ensure any existing index file is removed
        # so that the VectorStore starts from a clean state instead of appending.
        if force_reindex:
            if self.stop_check and self.stop_check():
                stats["stopped"] = True
                self._log_progress(
                    f"Stop requested for KB '{kb.name}' before resetting index",
                    0,
                    len(file_urls),
                )
                return stats
            self._reset_kb_index_contents(kb_id, index_path)

        vector_store = VectorStore(
            dimension=embedding_dim, config=self.config, index_path=str(index_path)
        )

        for i, file_url in enumerate(file_urls):
            if self.stop_check and self.stop_check():
                stats["stopped"] = True
                self._log_progress(
                    f"Stop requested for KB '{kb.name}'",
                    i,
                    len(file_urls),
                )
                break
            try:
                self._log_progress(f"Indexing file {i + 1}/{len(file_urls)}", i + 1, len(file_urls))

                # Check if already indexed and not forcing reindex
                if not force_reindex and not self._needs_indexing(kb_id, file_url):
                    stats["skipped_files"] += 1
                    continue

                # Index the file
                file_stats = self._index_single_file(kb_id, file_url, vector_store)

                if file_stats["success"]:
                    stats["indexed_files"] += 1
                    stats["total_chunks"] += file_stats["chunk_count"]
                else:
                    stats["error_files"] += 1
                    stats["errors"].append(
                        {"file_url": file_url, "error": file_stats.get("error", "Unknown error")}
                    )

            except Exception as e:
                logger.error(f"Error indexing file {file_url}: {e}")
                stats["error_files"] += 1
                stats["errors"].append({"file_url": file_url, "error": str(e)})

        if (
            stats["stopped"]
            and stats["indexed_files"] == 0
            and stats["skipped_files"] == 0
            and stats["error_files"] == 0
        ):
            return stats

        # Save vector store
        try:
            vector_store.save_index()
            self._log_progress("Saving index to disk", len(file_urls), len(file_urls))
        except Exception as e:
            logger.error(f"Error saving index: {e}")
            raise RAGException(f"Failed to save index: {e}")

        # Update KB statistics
        self._update_kb_stats(kb_id)
        self._record_kb_index_version(kb_id, kb, index_path, stats)

        if stats["stopped"]:
            self._log_progress(
                f"Indexing stopped: {stats['indexed_files']} files indexed",
                stats["indexed_files"] + stats["skipped_files"] + stats["error_files"],
                len(file_urls),
            )
        else:
            self._log_progress(
                f"Indexing complete: {stats['indexed_files']} files indexed",
                len(file_urls),
                len(file_urls),
            )

        return stats

    def _force_reindex_file_urls(self, kb_id: str, requested_file_urls: List[str]) -> List[str]:
        """Force reindex always rebuilds the complete current KB file set."""
        get_kb_files = getattr(self.kb_manager, "get_kb_files", None)
        if not callable(get_kb_files):
            return requested_file_urls

        kb_files = get_kb_files(kb_id) or []
        full_file_urls: List[str] = []
        seen: set[str] = set()
        for item in kb_files:
            if not isinstance(item, dict):
                continue
            file_url = str(item.get("file_url") or item.get("url") or "").strip()
            if not file_url or file_url in seen:
                continue
            full_file_urls.append(file_url)
            seen.add(file_url)
        return full_file_urls

    def _reset_kb_index_contents(self, kb_id: str, index_path: Path) -> None:
        """Clear persisted vectors/chunks before a full KB rebuild."""
        if index_path.exists():
            index_path.unlink()
        metadata_path = index_path.with_suffix(".meta.pkl")
        if metadata_path.exists():
            metadata_path.unlink()

        conn = getattr(self.storage, "_conn", None)
        if conn is None:
            return
        conn.execute("DELETE FROM rag_chunks WHERE kb_id = ?", (kb_id,))
        conn.execute(
            """
            UPDATE rag_kb_files
            SET indexed_at = NULL, chunk_count = 0
            WHERE kb_id = ?
            """,
            (kb_id,),
        )
        conn.commit()

    def _ensure_incremental_embedding_compatible(
        self,
        kb_id: str,
        kb: KnowledgeBase,
        current_embedding: Dict[str, Any],
    ) -> None:
        composition = {}
        if hasattr(self.storage, "get_kb_composition_status"):
            composition = self.storage.get_kb_composition_status(kb_id) or {}
        if not composition.get("has_index"):
            return

        latest_index = composition.get("latest_index") if isinstance(composition, dict) else None
        latest_index = latest_index if isinstance(latest_index, dict) else {}
        index_provider = latest_index.get("embedding_provider") or kb.embedding_provider
        index_model = latest_index.get("embedding_model") or kb.embedding_model
        index_dimension = latest_index.get("embedding_dimension") or kb.embedding_dimension

        current_provider = str(current_embedding.get("provider") or "").strip().lower()
        current_model = str(current_embedding.get("model") or "").strip()
        current_dimension = current_embedding.get("dimension")
        compatible = (
            str(index_provider or "").strip().lower() == current_provider
            and str(index_model or "").strip() == current_model
            and str(index_dimension or "") == str(current_dimension or "")
        )
        if not compatible:
            raise RAGException(
                "Embedding configuration changed; full re-embed is required before incremental indexing"
            )

    def _needs_indexing(self, kb_id: str, file_url: str) -> bool:
        """Check if file needs indexing."""
        conn = self.storage._conn
        cursor = conn.execute(
            """
            SELECT kf.indexed_at, c.markdown_updated_at
            FROM rag_kb_files kf
            LEFT JOIN catalog_items c ON kf.file_url = c.file_url
            WHERE kf.kb_id = ? AND kf.file_url = ?
        """,
            (kb_id, file_url),
        )

        row = cursor.fetchone()
        if not row:
            return True  # Not in KB, needs indexing

        indexed_at, markdown_updated_at = row

        if not indexed_at:
            return True  # Never indexed

        if markdown_updated_at and markdown_updated_at > indexed_at:
            return True  # Markdown updated after last index

        return False

    def _index_single_file(
        self, kb_id: str, file_url: str, vector_store: VectorStore
    ) -> Dict[str, Any]:
        """
        Index a single file.

        Returns dict with success status and statistics.
        """
        try:
            # Get markdown content
            from ai_actuarial.rights_site import require

            managed = require(self.storage, [(file_url, None)], ["embed"])
            markdown_data = self.storage.get_file_markdown(file_url)
            if not markdown_data or not markdown_data.get("markdown_content"):
                return {"success": False, "error": "No markdown content found", "chunk_count": 0}

            markdown_content = markdown_data["markdown_content"]

            # Get file metadata
            file_info = self._get_file_info(file_url)

            from ai_actuarial.report_material_site import chunk_source_version

            original = chunk_source_version(
                self.storage,
                self.storage.get_file_with_catalog(file_url),
                hashlib.sha256(markdown_content.encode()).hexdigest(),
            )
            if managed and not original:
                return {
                    "success": False,
                    "error": "rights_review: unbound original",
                    "chunk_count": 0,
                }
            # Chunk the markdown
            metadata = {
                "file_url": file_url,
                "title": file_info.get("title", ""),
                "source_site": file_info.get("source_site", ""),
                "kb_id": kb_id,
            }

            chunks = self.chunker.chunk_document(markdown_content, metadata)

            if not chunks:
                return {"success": False, "error": "No chunks created", "chunk_count": 0}

            # Generate embeddings
            chunk_texts = [chunk.content for chunk in chunks]
            provider = getattr(self.embedding_generator, "provider", None)
            if managed:
                inputs = [(file_url, original["raw_sha256"])]
                require(self.storage, inputs, ["embed"])
                if provider != "local":
                    require(
                        self.storage,
                        inputs,
                        ["send_text"],
                        target=provider or "unknown",
                        base_url=getattr(
                            getattr(self.embedding_generator, "config", None), "api_base_url", None
                        )
                        or "",
                    )
            embeddings = self.embedding_generator.generate_embeddings(chunk_texts)

            if len(embeddings) != len(chunks):
                return {
                    "success": False,
                    "error": f"Embedding count mismatch: {len(embeddings)} != {len(chunks)}",
                    "chunk_count": 0,
                }

            # Prepare vectors and metadata for vector store
            vectors = np.array(embeddings, dtype="float32")
            chunk_metadata = []

            for i, (chunk, embedding) in enumerate(zip(chunks, embeddings)):
                # Calculate embedding hash for change detection
                embedding_hash = hashlib.sha256(np.array(embedding).tobytes()).hexdigest()[:16]

                chunk_meta = {
                    "chunk_id": f"{kb_id}:{file_url}:{i}",
                    "kb_id": kb_id,
                    "file_url": file_url,
                    "chunk_index": chunk.chunk_index,
                    "content": chunk.content,
                    "token_count": chunk.token_count,
                    "section_hierarchy": chunk.section_hierarchy,
                    "embedding_hash": embedding_hash,
                    "title": file_info.get("title", ""),
                    "source_site": file_info.get("source_site", ""),
                    **({"original_version": original} if original else {}),
                }
                chunk_metadata.append(chunk_meta)

            previous_indices = self._find_file_vector_indices(vector_store, kb_id, file_url)
            previous_deleted_states = {
                idx: bool(vector_store.metadata[idx].get("_deleted", False))
                for idx in previous_indices
                if 0 <= idx < len(vector_store.metadata)
            }
            appended_start = len(vector_store.metadata)

            # Add to vector store (INCREMENTAL OPERATION)
            vector_store.add_vectors(vectors, chunk_metadata)

            # Updates are delete + insert: new vectors are appended, then old
            # active vectors for this file are soft-deleted from metadata.
            if previous_indices:
                self._soft_delete_vector_indices(vector_store, previous_indices)

            # Store chunks in database for tracking
            try:
                self._store_chunks(kb_id, file_url, chunks, embeddings)
                self._update_file_index_status(kb_id, file_url, len(chunks))
            except Exception:
                for idx in range(appended_start, len(vector_store.metadata)):
                    vector_store.metadata[idx]["_deleted"] = True
                for idx, was_deleted in previous_deleted_states.items():
                    if not (0 <= idx < len(vector_store.metadata)):
                        continue
                    if was_deleted:
                        vector_store.metadata[idx]["_deleted"] = True
                    else:
                        vector_store.metadata[idx].pop("_deleted", None)
                raise

            return {"success": True, "chunk_count": len(chunks)}

        except Exception as e:
            logger.error(f"Error indexing file {file_url}: {e}")
            return {"success": False, "error": str(e), "chunk_count": 0}

    def _find_file_vector_indices(
        self, vector_store: VectorStore, kb_id: str, file_url: str
    ) -> List[int]:
        if hasattr(vector_store, "find_indices_by_metadata"):
            return vector_store.find_indices_by_metadata(kb_id=kb_id, file_url=file_url)
        metadata = getattr(vector_store, "metadata", [])
        return [
            idx
            for idx, item in enumerate(metadata)
            if item.get("kb_id") == kb_id
            and item.get("file_url") == file_url
            and not item.get("_deleted", False)
        ]

    def _soft_delete_vector_indices(self, vector_store: VectorStore, indices: List[int]) -> int:
        if hasattr(vector_store, "remove_vectors"):
            return vector_store.remove_vectors(indices)
        removed = 0
        metadata = getattr(vector_store, "metadata", [])
        for idx in sorted(set(indices)):
            if not (0 <= idx < len(metadata)):
                continue
            if metadata[idx].get("_deleted", False):
                continue
            metadata[idx]["_deleted"] = True
            removed += 1
        return removed

    def _get_file_info(self, file_url: str) -> Dict[str, Any]:
        """Get file metadata from storage."""
        conn = self.storage._conn
        cursor = conn.execute(
            """
            SELECT title, source_site, content_type
            FROM files
            WHERE url = ?
        """,
            (file_url,),
        )

        row = cursor.fetchone()
        if not row:
            return {}

        return {"title": row[0] or "", "source_site": row[1] or "", "content_type": row[2] or ""}

    def _store_chunks(
        self, kb_id: str, file_url: str, chunks: List[Chunk], embeddings: List[List[float]]
    ) -> None:
        """Store chunk metadata in database."""
        conn = self.storage._conn
        timestamp = KnowledgeBase._get_timestamp()

        # Delete old chunks for this file in this KB
        conn.execute(
            """
            DELETE FROM rag_chunks
            WHERE kb_id = ? AND file_url = ?
        """,
            (kb_id, file_url),
        )

        # Insert new chunks
        for i, (chunk, embedding) in enumerate(zip(chunks, embeddings)):
            embedding_hash = hashlib.sha256(np.array(embedding).tobytes()).hexdigest()[:16]

            chunk_id = f"{kb_id}:{file_url}:{i}"

            conn.execute(
                """
                INSERT INTO rag_chunks
                (chunk_id, kb_id, file_url, chunk_index, content, token_count,
                 section_hierarchy, embedding_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    chunk_id,
                    kb_id,
                    file_url,
                    chunk.chunk_index,
                    chunk.content,
                    chunk.token_count,
                    chunk.section_hierarchy,
                    embedding_hash,
                    timestamp,
                ),
            )

        conn.commit()

    def _record_kb_index_version(
        self,
        kb_id: str,
        kb: KnowledgeBase,
        index_path: Path,
        stats: Dict[str, Any],
    ) -> None:
        """Record the embedding runtime used for the current index artifact."""
        create_index_version = getattr(self.storage, "create_kb_index_version", None)
        if not callable(create_index_version):
            return

        current_embedding = self.kb_manager.get_current_embedding_metadata()
        current_kb = self.kb_manager.get_kb(kb_id) or kb
        chunk_count = getattr(current_kb, "chunk_count", None)
        if chunk_count in (None, ""):
            chunk_count = int(stats.get("total_chunks") or 0)

        if stats.get("stopped"):
            status = "stopped"
        elif int(stats.get("error_files") or 0) > 0:
            status = "error"
        else:
            status = "ready"

        try:
            create_index_version(
                kb_id=kb_id,
                embedding_provider=current_embedding["provider"],
                embedding_model=current_embedding["model"],
                embedding_dimension=current_embedding["dimension"],
                index_type=getattr(current_kb, "index_type", None) or kb.index_type,
                chunk_count=int(chunk_count or 0),
                status=status,
                artifact_path=str(index_path),
            )
        except Exception as exc:
            if status == "ready":
                logger.error(
                    "Failed to record ready KB index version for %s; index artifact was retained",
                    kb_id,
                    exc_info=True,
                )
                raise RAGException(
                    f"Failed to record ready KB index version for '{kb_id}': {exc}"
                ) from exc
            logger.warning(
                "Failed to record KB index version for %s; index artifact was still written",
                kb_id,
                exc_info=True,
            )

    def _update_file_index_status(self, kb_id: str, file_url: str, chunk_count: int) -> None:
        """Update file indexing status in rag_kb_files."""
        conn = self.storage._conn
        with self.storage.transaction(immediate=True):
            before = self.storage._ready_data_builder_metadata_snapshot(file_url)
            timestamp = KnowledgeBase._get_timestamp()
            conn.execute(
                """
                UPDATE rag_kb_files
                SET indexed_at = ?, chunk_count = ?
                WHERE kb_id = ? AND file_url = ?
            """,
                (timestamp, chunk_count, kb_id, file_url),
            )

            # Also update catalog_items
            conn.execute(
                """
                UPDATE catalog_items
                SET rag_indexed = 1, rag_indexed_at = ?, rag_chunk_count = ?
                WHERE file_url = ?
            """,
                (timestamp, chunk_count, file_url),
            )
            self.storage._mark_ready_data_builder_metadata_change(
                file_url=file_url,
                before=before,
            )

    def _update_kb_stats(self, kb_id: str) -> None:
        """Update knowledge base statistics."""
        conn = self.storage._conn
        timestamp = KnowledgeBase._get_timestamp()

        # Count total chunks
        cursor = conn.execute(
            """
            SELECT COUNT(*)
            FROM rag_chunks
            WHERE kb_id = ?
        """,
            (kb_id,),
        )
        total_chunks = cursor.fetchone()[0]

        # Update KB
        conn.execute(
            """
            UPDATE rag_knowledge_bases
            SET chunk_count = ?, updated_at = ?
            WHERE kb_id = ?
        """,
            (total_chunks, timestamp, kb_id),
        )

        conn.commit()

    def _log_progress(self, message: str, current: int, total: int) -> None:
        """Log progress and call callback if provided."""
        logger.info(f"{message} ({current}/{total})")

        if self.progress_callback:
            try:
                self.progress_callback(message, current, total)
            except Exception as e:
                logger.error(f"Error in progress callback: {e}")
