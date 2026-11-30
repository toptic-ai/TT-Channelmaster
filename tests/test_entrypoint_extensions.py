"""Tests for unpack_config_extensions in docker/extensions.sh.

docker/entrypoint.sh sources that file and calls the function in its root
setup section. Each test sources it in a fresh bash under the entrypoint's
`set -euo pipefail` and unpacks an archive made by the real packer
(channelmaster.extension_bundle), so the layout matches what the k3s deploy ships.
"""

import os
import shlex
import stat
import subprocess

import pytest

from channelmaster.extension_bundle import EXTENSIONS_ARCHIVE_NAME, build_bundle

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_EXTENSIONS_SH = os.path.join(_REPO_ROOT, 'docker', 'extensions.sh')

# Files the role's extensions consist of, relative to the config folder.
EXTENSION_FILES = {'skills/commit/SKILL.md': '# Commit skill\n',
                   'mcp/echo_server.py': 'print("echo")\n'}
# The archive members: folders, as the packer receives them.
EXTENSION_PATHS = ['mcp', 'skills/commit']
# What the config folder already holds before unpacking (the docker case).
EXISTING_FILES = {'channelmaster.yaml': 'roles: {}\n',
                  'roles/a.md': '# Role a\n'}
# Owner-only modes, so the test can tell whether unpacking made them readable for other users.
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700


def _write_files(root, files):
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _files_under(root):
    """Every file below root as {relative path: content}."""
    found = {}
    for dirpath, _, filenames in os.walk(root):
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            with open(path) as f:
                found[os.path.relpath(path, root)] = f.read()
    return found


@pytest.fixture
def mount_dir(tmp_path):
    """The ConfigMap mount holding an archive of EXTENSION_FILES."""
    source = tmp_path / 'source'
    _write_files(source, EXTENSION_FILES)
    directory = tmp_path / 'mount'
    directory.mkdir()
    build_bundle(str(source), EXTENSION_PATHS, str(directory / EXTENSIONS_ARCHIVE_NAME))
    return directory


@pytest.fixture
def config_root(tmp_path):
    directory = tmp_path / 'config'
    directory.mkdir()
    return directory


def _unpack(mount, root):
    script = (f'set -euo pipefail\n'
              f'source {shlex.quote(_EXTENSIONS_SH)}\n'
              f'unpack_config_extensions {shlex.quote(str(mount))} {shlex.quote(str(root))}')
    return subprocess.run(['bash', '-c', script], capture_output=True, text=True)


def test_unpack_places_files_under_the_config_root(mount_dir, config_root):
    result = _unpack(mount_dir, config_root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _files_under(config_root) == EXTENSION_FILES


def test_unpacked_files_are_readable_by_every_user(tmp_path, config_root):
    # Root unpacks; the agents run as user claude and must read the tree.
    source = tmp_path / 'source'
    _write_files(source, EXTENSION_FILES)
    for relative in EXTENSION_FILES:
        (source / relative).chmod(PRIVATE_FILE_MODE)
    for relative in EXTENSION_PATHS:
        (source / relative).chmod(PRIVATE_DIR_MODE)
    mount = tmp_path / 'mount'
    mount.mkdir()
    build_bundle(str(source), EXTENSION_PATHS, str(mount / EXTENSIONS_ARCHIVE_NAME))

    result = _unpack(mount, config_root)
    assert result.returncode == 0, result.stdout + result.stderr
    for relative in EXTENSION_FILES:
        assert os.stat(config_root / relative).st_mode & stat.S_IROTH, relative
    for relative in EXTENSION_PATHS:
        mode = os.stat(config_root / relative).st_mode
        assert mode & stat.S_IROTH and mode & stat.S_IXOTH, relative


def test_unpack_leaves_existing_files_alone(mount_dir, config_root):
    # config root already holds channelmaster.yaml and roles/a.md (the docker case)
    _write_files(config_root, EXISTING_FILES)
    result = _unpack(mount_dir, config_root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (config_root / 'channelmaster.yaml').exists() and (config_root / 'roles' / 'a.md').exists()
    assert _files_under(config_root) == {**EXISTING_FILES, **EXTENSION_FILES}


def test_unpack_without_an_archive_is_a_no_op(tmp_path, config_root):
    # An optional ConfigMap that does not exist mounts as an empty folder.
    mount = tmp_path / 'mount'
    mount.mkdir()
    _write_files(config_root, EXISTING_FILES)
    result = _unpack(mount, config_root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _files_under(config_root) == EXISTING_FILES


def test_unpack_without_the_mount_folder_is_a_no_op(tmp_path, config_root):
    # Docker has no extensions mount: it bind-mounts the whole config folder.
    _write_files(config_root, EXISTING_FILES)
    result = _unpack(tmp_path / 'no-such-mount', config_root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _files_under(config_root) == EXISTING_FILES


def test_archive_name_matches_the_packer():
    script = f'set -euo pipefail\nsource {shlex.quote(_EXTENSIONS_SH)}\nprintf %s "$EXTENSIONS_ARCHIVE_NAME"'
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == EXTENSIONS_ARCHIVE_NAME
