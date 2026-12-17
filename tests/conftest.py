import sys
from pathlib import Path

import pytest

from lcm_loader import loader

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


@pytest.fixture(autouse=True)
def clean_registry(tmp_path, monkeypatch):
    """Each test gets its own cache dir and leaves no package registered."""
    monkeypatch.setenv("LCM_LOADER_CACHE_DIR", str(tmp_path / "cache"))
    before = set(loader._registry.by_module)
    yield
    for module in set(loader._registry.by_module) - before:
        loader.unregister(module)
