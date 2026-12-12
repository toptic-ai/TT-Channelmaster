"""Which relative paths in a config name something in its config folder.

The config loader makes MCP server script paths absolute by these rules, and
the extension bundle ships the same files to k3s by them, so every path the
loader resolves is one the pod receives. Standard library only: the bundle
runs at deploy time under the host's python3, which may be older than the
image's.
"""

from __future__ import annotations

import os


# Folder in the config that holds MCP server scripts. The extension bundle
# ships it whole, whether or not a role names it, so helper modules a script
# imports arrive too. A missing path below it is taken for a misspelt script.
MCP_DIR_NAME = 'mcp'


class ConfigPathError(ValueError):
    """An argument meant as a config-folder path that the folder cannot serve.

    The message completes a sentence that starts with the argument, such as
    "arg 'mcp/x.py' not found in the config folder /configs/demo"."""


def _leaves_config_dir(normalized: str) -> bool:
    return normalized == os.pardir or normalized.startswith(os.pardir + os.sep)


def inside_config_dir(path: str) -> str | None:
    """The normalized form of a relative path if it names something below the
    config folder, else None. The folder itself does not count: shipping it
    would pack the whole config."""
    normalized = os.path.normpath(path)
    if normalized == os.curdir or _leaves_config_dir(normalized):
        return None
    return normalized


def mcp_arg_path(arg, config_dir: str) -> str | None:
    """The normalized config-folder path an `mcp_servers` arg names, or None
    when the arg is an ordinary argument: a flag, a port, an absolute path, or
    a word the config folder holds nothing by.

    Raises ConfigPathError when the arg is meant as a config-folder path that
    neither backend can serve: it leaves the config folder yet exists from
    there (docker mounts only that folder, k3s ships only from it), or it lies
    below MCP_DIR_NAME and does not exist (a misspelt script name would
    otherwise pass as a plain word and fail only in the agent's session).
    """
    if not isinstance(arg, str) or os.path.isabs(arg):
        return None
    normalized = os.path.normpath(arg)
    if _leaves_config_dir(normalized):
        if os.path.exists(os.path.join(config_dir, normalized)):
            raise ConfigPathError(f"leaves the config folder {config_dir}")
        return None
    inside = inside_config_dir(arg)
    if inside is None:
        return None
    if os.path.exists(os.path.join(config_dir, inside)):
        return inside
    # Only a path below the folder: `mcp` alone is also a common subcommand name.
    if inside.startswith(MCP_DIR_NAME + os.sep):
        raise ConfigPathError(f"not found in the config folder {config_dir}")
    return None
