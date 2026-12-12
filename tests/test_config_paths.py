"""Tests for channelmaster.config_paths: the one rule for which relative
paths in a config name something in its config folder, shared by the config
loader and the extension bundle."""

import os
import subprocess
import sys

import pytest

from channelmaster.config_paths import MCP_DIR_NAME, ConfigPathError, inside_config_dir, mcp_arg_path

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


@pytest.fixture
def config_dir(tmp_path):
    """A config folder holding mcp/deploy.py and tools/extra.py, next to a
    sibling folder shared/ that holds deploy.py."""
    directory = tmp_path / 'config'
    for relative in (os.path.join(MCP_DIR_NAME, 'deploy.py'), os.path.join('tools', 'extra.py')):
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('')
    (tmp_path / 'shared').mkdir()
    (tmp_path / 'shared' / 'deploy.py').write_text('')
    return directory


@pytest.mark.parametrize('path, expected', [('skills/commit', 'skills/commit'),
                                            ('./skills/../mcp/x.py', 'mcp/x.py'),
                                            ('.', None),
                                            ('', None),
                                            ('..', None),
                                            ('../shared/x', None)])
def test_inside_config_dir(path, expected):
    assert inside_config_dir(path) == expected


@pytest.mark.parametrize('arg, expected', [('mcp/deploy.py', 'mcp/deploy.py'),
                                           ('./tools/extra.py', 'tools/extra.py'),
                                           ('mcp', 'mcp')])
def test_an_existing_path_in_the_config_folder_is_a_path(config_dir, arg, expected):
    assert mcp_arg_path(arg, str(config_dir)) == expected


@pytest.mark.parametrize('arg', ['--read-only', 'serve', '8080', '/opt/mcp/server.py', '.', '',
                                 '../nowhere.py', 'tools/missing.py', 3000])
def test_other_args_are_plain_arguments(config_dir, arg):
    assert mcp_arg_path(arg, str(config_dir)) is None


def test_an_arg_that_leaves_the_config_folder_and_exists_there_raises(config_dir):
    with pytest.raises(ConfigPathError, match='leaves the config folder'):
        mcp_arg_path('../shared/deploy.py', str(config_dir))


@pytest.mark.parametrize('arg', ['mcp/deplyo.py', './mcp/sub/missing.py'])
def test_a_missing_arg_under_the_mcp_folder_raises(config_dir, arg):
    with pytest.raises(ConfigPathError, match='not found in the config folder'):
        mcp_arg_path(arg, str(config_dir))


def test_the_bare_word_mcp_without_the_folder_is_a_plain_argument(tmp_path):
    """Only a path below mcp/ is taken for a misspelt script: `mcp` alone is
    also a common subcommand name (`some-tool mcp`)."""
    assert mcp_arg_path(MCP_DIR_NAME, str(tmp_path)) is None


def test_the_config_loader_does_not_import_the_deploy_time_packer():
    script = 'import sys, channelmaster.config; print("channelmaster.extension_bundle" in sys.modules)'
    result = subprocess.run([sys.executable, '-c', script], cwd=_REPO_ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'False'
