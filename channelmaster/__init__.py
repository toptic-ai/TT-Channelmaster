"""TT-Channelmaster — event-driven AI agent orchestrator for toptic.ai."""

import os

# The VERSION file at the repository root is the one source of the version:
# the deploy scripts and the container entrypoint read it too. The image
# copies it to /app/VERSION, next to /app/channelmaster/, the same layout.
_VERSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'VERSION')
UNKNOWN_VERSION = 'unknown'


def _read_version() -> str:
    try:
        with open(_VERSION_FILE) as f:
            return f.read().strip() or UNKNOWN_VERSION
    except OSError:
        return UNKNOWN_VERSION


__version__ = _read_version()
