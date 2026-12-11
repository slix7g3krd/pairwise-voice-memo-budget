import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mobile import pipeline  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_pipeline_singleton():
    """每个用例前后清空模块级默认应用，避免单例状态串扰。"""
    pipeline.reset()
    yield
    pipeline.reset()
