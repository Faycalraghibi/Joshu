"""Semantic memory system using ChromaDB for long-term conversation recall."""

from __future__ import annotations

import importlib.util
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Optional dependencies (`joshu[use]`): only checked here, imported when
# semantic memory is used. Importing chromadb takes seconds (and pulls in
# httpx), and this module is loaded at startup.
CHROMADB_AVAILABLE = importlib.util.find_spec("chromadb") is not None
SENTENCE_TRANSFORMERS_AVAILABLE = importlib.util.find_spec("sentence_transformers") is not None


@dataclass
class SemanticMemoryEntry:
    """Represents a semantically searchable memory entry."""

    id: str
    content: str
    role: str
    session_id: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    timestamp: Optional[float] = None


class SemanticMemory:
    """
    Semantic memory system using ChromaDB for vector storage and sentence-transformers for embeddings.

    This allows Joshu to recall relevant past conversations based on semantic similarity,
    not just keyword matching or recency.
    """

    def __init__(
        self,
        collection_name: str = "joshu_memories",
        persist_directory: Optional[Path] = None,
        embedding_model: str = "all-MiniLM-L6-v2",
    ) -> None:
        """
        Initialize semantic memory system.

        Args:
            collection_name: Name of the ChromaDB collection
            persist_directory: Directory to persist ChromaDB data. If None, uses .joshu_chromadb
            embedding_model: Name of the sentence-transformers model to use
        """
        if not CHROMADB_AVAILABLE or not SENTENCE_TRANSFORMERS_AVAILABLE:
            self._enabled = False
            # Optional feature (pip install -e .[use]); not worth a warning on every start
            logger.debug("Semantic memory disabled: chromadb / sentence-transformers not installed")
            self.client = None
            self.collection = None
            self.embedding_model = None
            return

        self._enabled = True
        self.collection_name = collection_name
        self._model_name = embedding_model
        self.client = None
        self.collection = None
        self.embedding_model = None
        self._loaded = False
        self._load_lock = threading.Lock()

        # Set up persist directory
        if persist_directory is None:
            persist_directory = Path.cwd() / ".joshu_chromadb"
        self.persist_directory = Path(persist_directory)

    def _load(self) -> None:
        """
        Open the ChromaDB collection and load the embedding model, on first
        use: together they take seconds, and a SemanticMemory is created at
        every start.
        """
        if self._loaded or not self._enabled:
            return
        with self._load_lock:
            if self._loaded or not self._enabled:
                return
            if os.name == "nt":
                os.environ.setdefault("FOR_DISABLE_CONSOLE_CTRL_HANDLER", "1")
            self._loaded = True
            collection_name = self.collection_name
            embedding_model = self._model_name
            self.persist_directory.mkdir(parents=True, exist_ok=True)

            # Initialize ChromaDB client (persistent, local mode)
            try:
                import chromadb
                from chromadb.config import Settings

                self.client = chromadb.PersistentClient(
                    path=str(self.persist_directory),
                    settings=Settings(anonymized_telemetry=False, allow_reset=True),
                )

                # Get or create collection
                self.collection = self.client.get_or_create_collection(
                    name=collection_name,
                    metadata={"description": "Joshu semantic memory for conversation recall"},
                )

                logger.info(f"Initialized ChromaDB collection: {collection_name}")
            except Exception as e:
                logger.error(f"Failed to initialize ChromaDB: {e}")
                self._enabled = False
                self.client = None
                self.collection = None

            # Load embedding model
            try:
                from joshu.core.embeddings import load_sentence_transformer

                self.embedding_model = load_sentence_transformer(embedding_model)
                logger.info(f"Loaded embedding model: {embedding_model}")
            except Exception as e:
                logger.error(f"Failed to load embedding model: {e}")
                self._enabled = False
                self.embedding_model = None

    @property
    def enabled(self) -> bool:
        """Check if semantic memory is enabled."""
        return self._enabled

    def add_memory(
        self,
        content: str,
        role: str = "user",
        session_id: Optional[str] = None,
        entry_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        timestamp: Optional[float] = None,
    ) -> bool:
        """
        Add a memory entry to the semantic database.

        Args:
            content: The content to store
            role: Role of the speaker (user, assistant, system)
            session_id: Optional session ID
            entry_id: Optional entry ID. If None, generates one
            metadata: Optional metadata dictionary
            timestamp: Optional timestamp. If None, uses current time

        Returns:
            True if successful, False otherwise
        """
        self._load()
        if not self._enabled or self.collection is None or self.embedding_model is None:
            logger.debug("Semantic memory disabled, skipping add")
            return False

        if not content or not content.strip():
            return False

        try:
            import uuid

            if entry_id is None:
                entry_id = str(uuid.uuid4())

            if timestamp is None:
                timestamp = time.time()

            # Prepare metadata
            doc_metadata = {"role": role, "timestamp": str(timestamp)}
            if session_id:
                doc_metadata["session_id"] = session_id
            if metadata:
                doc_metadata.update(metadata)

            # Add to collection (ChromaDB will generate embedding automatically if we provide document)
            # We'll use the content directly and let ChromaDB handle embedding via query_embeddings
            # Actually, ChromaDB needs us to provide embeddings or use its default embedder
            # Since we have sentence-transformers, we'll generate embeddings manually for better control

            # Generate embedding
            embedding = self.embedding_model.encode(content, convert_to_numpy=True).tolist()

            # Add to ChromaDB collection
            self.collection.add(
                ids=[entry_id],
                embeddings=[embedding],
                documents=[content],
                metadatas=[doc_metadata],
            )

            logger.debug(f"Added semantic memory entry: {entry_id[:8]}...")
            return True

        except Exception as e:
            logger.error(f"Failed to add semantic memory: {e}")
            return False

    def search(
        self,
        query: str,
        limit: int = 5,
        session_id: Optional[str] = None,
        role: Optional[str] = None,
        min_score: float = 0.0,
    ) -> List[SemanticMemoryEntry]:
        """
        Search for semantically similar memories.

        Args:
            query: Query string to search for
            limit: Maximum number of results to return
            session_id: Optional filter by session ID
            role: Optional filter by role (user, assistant, system)
            min_score: Minimum similarity score (0-1)

        Returns:
            List of SemanticMemoryEntry objects, sorted by relevance
        """
        self._load()
        if not self._enabled or self.collection is None or self.embedding_model is None:
            logger.debug("Semantic memory disabled, returning empty results")
            return []

        if not query or not query.strip():
            return []

        try:
            # Generate query embedding
            query_embedding = self.embedding_model.encode(query, convert_to_numpy=True).tolist()

            # Build where clause for filtering
            where_clause = {}
            if session_id:
                where_clause["session_id"] = session_id
            if role:
                where_clause["role"] = role

            # Query ChromaDB
            if where_clause:
                results = self.collection.query(
                    query_embeddings=[query_embedding], n_results=limit, where=where_clause
                )
            else:
                results = self.collection.query(query_embeddings=[query_embedding], n_results=limit)

            # Convert results to SemanticMemoryEntry objects
            entries = []
            if results and results.get("ids") and len(results["ids"][0]) > 0:
                ids = results["ids"][0]
                documents = results["documents"][0]
                metadatas = results["metadatas"][0] if results.get("metadatas") else [{}] * len(ids)
                distances = (
                    results["distances"][0] if results.get("distances") else [0.0] * len(ids)
                )

                for i, entry_id in enumerate(ids):
                    # Convert distance to similarity score (ChromaDB returns L2 distance, lower is better)
                    # For cosine similarity, we want to convert distance to similarity
                    # If using cosine distance, similarity = 1 - distance
                    # For L2 distance, we'll approximate: similarity ≈ 1 / (1 + distance)
                    similarity = 1.0 / (1.0 + distances[i]) if distances[i] > 0 else 1.0

                    if similarity >= min_score:
                        metadata = metadatas[i] if i < len(metadatas) else {}

                        entry = SemanticMemoryEntry(
                            id=entry_id,
                            content=documents[i] if i < len(documents) else "",
                            role=metadata.get("role", "user"),
                            session_id=metadata.get("session_id"),
                            metadata={
                                k: v
                                for k, v in metadata.items()
                                if k not in ["role", "session_id", "timestamp"]
                            },
                            timestamp=float(metadata.get("timestamp", time.time())),
                        )
                        entries.append(entry)

            logger.debug(f"Semantic search found {len(entries)} results for query: {query[:50]}...")
            return entries

        except Exception as e:
            logger.error(f"Failed to search semantic memory: {e}")
            return []

    def get_relevant_context(
        self, query: str, max_results: int = 5, session_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Get relevant conversation context based on semantic similarity.

        This is a convenience method that returns context in the format
        expected by the conversation system.

        Args:
            query: Query string to find relevant context
            max_results: Maximum number of context entries to return
            session_id: Optional session ID filter

        Returns:
            List of context dictionaries with 'role' and 'content' keys
        """
        entries = self.search(query, limit=max_results, session_id=session_id)

        return [
            {
                "role": entry.role,
                "content": entry.content,
                "timestamp": entry.timestamp,
                "metadata": entry.metadata or {},
            }
            for entry in entries
        ]

    def delete_by_session(self, session_id: str) -> int:
        """
        Delete all memories from a specific session.

        Args:
            session_id: Session ID to delete

        Returns:
            Number of entries deleted
        """
        self._load()
        if not self._enabled or self.collection is None:
            return 0

        try:
            # Query for entries with this session_id
            results = self.collection.get(where={"session_id": session_id})

            if results and results.get("ids"):
                deleted_count = len(results["ids"])
                # Delete by IDs
                self.collection.delete(ids=results["ids"])
                logger.debug(f"Deleted {deleted_count} semantic memories for session: {session_id}")
                return deleted_count

            return 0

        except Exception as e:
            logger.error(f"Failed to delete semantic memories by session: {e}")
            return 0

    def clear(self) -> bool:
        """
        Clear all semantic memories.

        Returns:
            True if successful, False otherwise
        """
        self._load()
        if not self._enabled or self.client is None:
            return False

        try:
            # Delete the collection and recreate it
            self.client.delete_collection(name=self.collection_name)
            self.collection = self.client.create_collection(
                name=self.collection_name,
                metadata={"description": "Joshu semantic memory for conversation recall"},
            )
            logger.info("Cleared all semantic memories")
            return True

        except Exception as e:
            logger.error(f"Failed to clear semantic memories: {e}")
            return False

    def count(self) -> int:
        """
        Get the total number of stored memories.

        Returns:
            Number of memories stored
        """
        self._load()
        if not self._enabled or self.collection is None:
            return 0

        try:
            return self.collection.count()
        except Exception as e:
            logger.error(f"Failed to count semantic memories: {e}")
            return 0

    def close(self) -> None:
        """Close the semantic memory system and cleanup resources."""
        if not self._enabled:
            return

        try:
            import gc

            # Clear references to ChromaDB objects
            self.collection = None

            # Explicitly clear the client to release database connections
            if self.client is not None:
                try:
                    # ChromaDB's PersistentClient doesn't have an explicit close,
                    # but we can help by clearing references and forcing GC
                    self.client = None
                except Exception as e:
                    logger.debug(f"Error clearing client: {e}")

            self.embedding_model = None

            # Force garbage collection to release file handles immediately
            # This is especially important on Windows where file handles
            # aren't released as quickly as on Unix systems
            gc.collect()

            logger.debug("Semantic memory system closed")
        except Exception as e:
            logger.debug(f"Error closing semantic memory: {e}")
