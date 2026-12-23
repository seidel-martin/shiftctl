from pathlib import Path

import pytest

from shiftctl.config import load_config

ROOT = Path(__file__).parent.parent


@pytest.fixture
def config():
    return load_config(ROOT / "shiftctl.yaml")
