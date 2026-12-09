"""Models are built one at a time: concurrent builds corrupt each other."""

import sys
import threading
import time
from types import SimpleNamespace

from joshu.core.embeddings import load_sentence_transformer


def test_concurrent_loads_never_overlap(monkeypatch):
    building = []
    overlaps = []
    lock = threading.Lock()

    class FakeModel:
        def __init__(self, name):
            with lock:
                building.append(name)
                if len(building) > 1:
                    overlaps.append(list(building))
            time.sleep(0.05)
            with lock:
                building.remove(name)
            self.name = name

    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=FakeModel)
    )
    models = []
    threads = [
        threading.Thread(target=lambda: models.append(load_sentence_transformer("m")))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert overlaps == []
    assert [m.name for m in models] == ["m"] * 4
