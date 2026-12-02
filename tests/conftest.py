import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("DB_PATH", str(ROOT / "data" / "test_import.sqlite"))


@pytest.fixture()
def tmp_path():
    """Sustituye el fixture de pytest para evitar el temp ACL de Windows."""
    base = ROOT / "test_tmp"
    base.mkdir(exist_ok=True)
    path = base / uuid.uuid4().hex
    path.mkdir(parents=True, exist_ok=True)
    return path
