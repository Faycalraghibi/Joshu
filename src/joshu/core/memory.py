"""Memory store with storage backend support."""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
from typing import Dict, Optional

from .storage import EntryType, JsonFileStorage, StorageBackend, StorageEntry

logger = logging.getLogger(__name__)


class MemoryStore:
    """Memory store that can use different storage backends."""

    def __init__(self, storage_backend: Optional[StorageBackend] = None) -> None:
        """
        Initialize memory store.

        Args:
            storage_backend: Storage backend to use. If None, creates a JsonFileStorage.
        """
        if storage_backend is None:
            storage_backend = JsonFileStorage(Path.cwd() / ".joshu_memory.json")

        self.storage = storage_backend
        self._cache: Dict[str, str] = {}  # In-memory cache for fast access
        self._load_cache()

    def _load_cache(self) -> None:
        """Load memory entries from storage into cache."""
        from .storage import QueryFilter

        try:
            filter = QueryFilter(entry_type=EntryType.MEMORY, limit=None)
            entries = self.storage.query_entries(filter)
            # query_entries returns newest-first; keep the most recent value per key
            cache: Dict[str, str] = {}
            for entry in entries:
                key = entry.data.get("key")
                value = entry.data.get("value")
                if isinstance(key, str) and isinstance(value, str) and key not in cache:
                    cache[key] = value
            self._cache = cache
            logger.debug(f"Loaded {len(self._cache)} memory entries from storage")
        except Exception as e:
            logger.warning(f"Failed to load memory cache: {e}")
            self._cache = {}

    def get(self, key: str) -> Optional[str]:
        """Get a value from memory."""
        # Check cache first
        if key in self._cache:
            return self._cache[key]

        # Try to load from storage
        try:
            from .storage import QueryFilter

            filter = QueryFilter(entry_type=EntryType.MEMORY)
            entries = self.storage.query_entries(filter)
            for entry in entries:
                if entry.data.get("key") == key:
                    value = entry.data.get("value", "")
                    if isinstance(value, str):
                        self._cache[key] = value
                        return value
        except Exception as e:
            logger.warning(f"Failed to get memory entry from storage: {e}")

        return None

    def set(self, key: str, value: str) -> None:
        """Set a value in memory, replacing any existing entries for the same key."""
        self._cache[key] = value

        # Save to storage (update existing entry in place and prune any duplicates)
        try:
            from .storage import QueryFilter

            filter = QueryFilter(entry_type=EntryType.MEMORY, limit=None)
            existing = [
                entry
                for entry in self.storage.query_entries(filter)
                if entry.data.get("key") == key
            ]
            if existing:
                entry_id = existing[0].id
                for duplicate in existing[1:]:
                    self.storage.delete_entry(duplicate.id)
            else:
                entry_id = str(uuid.uuid4())

            entry = StorageEntry(
                id=entry_id,
                type=EntryType.MEMORY,
                data={"key": key, "value": value},
                timestamp=time.time(),
                metadata={"key": key},
            )
            self.storage.save_entry(entry)
        except Exception as e:
            logger.warning(f"Failed to save memory entry to storage: {e}")

    def delete(self, key: str) -> bool:
        """Delete a key from memory."""
        if key in self._cache:
            del self._cache[key]

        # Delete all matching entries from storage (including any legacy duplicates)
        try:
            from .storage import QueryFilter

            filter = QueryFilter(entry_type=EntryType.MEMORY, limit=None)
            entries = self.storage.query_entries(filter)
            deleted = False
            for entry in entries:
                if entry.data.get("key") == key:
                    if self.storage.delete_entry(entry.id):
                        deleted = True
            return deleted
        except Exception as e:
            logger.warning(f"Failed to delete memory entry from storage: {e}")

        return False

    def clear(self) -> None:
        """Clear all memory entries."""
        self._cache.clear()

        # Clear from storage
        try:
            from .storage import QueryFilter

            filter = QueryFilter(entry_type=EntryType.MEMORY)
            self.storage.delete_entries(filter)
        except Exception as e:
            logger.warning(f"Failed to clear memory entries from storage: {e}")

    @property
    def kv(self) -> Dict[str, str]:
        """Get the key-value cache (for backward compatibility)."""
        return self._cache
