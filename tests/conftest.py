"""
Shared fixtures for nagori tests.
"""
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def isolate_nagori_root(tmp_path: Path):
    """
    Redirect NAGORI_ROOT to a temp directory for test isolation.

    This prevents tests from reading/writing to the real ~/.nagori/ directory.
    All registry, session, and state operations will use tmp_path/.nagori-home.
    """
    nagori_home = tmp_path / ".nagori-home"
    nagori_home.mkdir()
    with patch("nagori.utils.NAGORI_ROOT", nagori_home):
        yield nagori_home
