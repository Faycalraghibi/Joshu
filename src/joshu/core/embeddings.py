"""
Loading sentence-transformers models.

Building a model is not thread-safe: transformers patches torch module
initialisation for the whole process while it loads weights, so two models
built at once (the semantic-memory worker and the attention mechanism, say)
can end up with empty "meta" tensors and fail with "Cannot copy out of meta
tensor". Every load goes through one lock.
"""

from __future__ import annotations

import threading
from typing import Any

_LOAD_LOCK = threading.Lock()


def load_sentence_transformer(name: str) -> Any:
    """A SentenceTransformer for `name`, built while no other one is."""
    from sentence_transformers import SentenceTransformer

    with _LOAD_LOCK:
        return SentenceTransformer(name)
