"""Shared pytest fixtures and path setup for tt-channelmaster tests."""

import os
import sys

# Make the repo root importable so tests can do `from channelmaster.xxx import ...`
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
