"""Tests for channelmaster.extension_bundle: which files a config's roles
reference, and the archive the k3s deploy ships them in."""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile

import pytest
import yaml

from channelmaster import extension_bundle
from channelmaster.extension_bundle import (EXTENSIONS_ARCHIVE_NAME, ExtensionBundleError, build_bundle,
                                            collect_extension_paths)

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_CONFIG_FILE_NAME = 'channelmaster.yaml'
# Line length of the base64 in `kubectl kustomize` output (kustomize v5.7.1,
# kubectl v1.34), counted in the rendered ConfigMap.
_KUSTOMIZE_BASE64_LINE_LENGTH = 70
# Bytes of the last-applied-configuration annotation that are not the archive's
# base64 or its escaped newlines: the annotation key plus the ConfigMap's
# apiVersion, kind, name, namespace, instance label and data key as compact
# JSON. Measured on a rendered overlay with a 63-character profile, the longest
# a label value allows.
_MEASURED_NON_ARCHIVE_ANNOTATION_BYTES = 369

# A role that uses every kind of extension: a skill, a plugin, and an MCP
# server whose args name a file under the config folder plus a plain flag.
TESTER_CONFIG = {'roles': {'tester': {'skills': ['skills/commit'],
                                      'plugins': ['plugins/reporter'],
                                      'mcp_servers': {'deploy': {'command': 'python3',
                                                                 'args': ['tools/extra.py', '--flag']}}}}}


@pytest.fixture
def config_dir(tmp_path):
    directory = tmp_path / 'config'
    files = {'skills/commit/SKILL.md': '# Commit skill\n',
             'plugins/reporter/plugin.json': '{"name": "reporter"}\n',
             'mcp/deploy.py': 'print("deploy")\n',
             'tools/extra.py': 'print("extra")\n'}
    for relative, content in files.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return directory


def _files_under(root):
    """Every file below root as {relative path: content}."""
    found = {}
    for dirpath, _, filenames in os.walk(root):
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            with open(path) as f:
                found[os.path.relpath(path, root)] = f.read()
    return found


def _run_cli(config_dir, archive):
    return subprocess.run([sys.executable, '-m', 'channelmaster.extension_bundle', str(config_dir), str(archive)],
                          cwd=_REPO_ROOT,
                          capture_output=True,
                          text=True)


# Collecting paths

def test_collects_skills_plugins_mcp_args_and_mcp_dir(config_dir):
    config = TESTER_CONFIG
    assert collect_extension_paths(config, str(config_dir)) == [
        'mcp', 'plugins/reporter', 'skills/commit', 'tools/extra.py']


def test_no_extensions_collects_nothing(config_dir):
    # The fixture's mcp/ folder is always collected, so remove it to see a
    # config folder that really has nothing to ship.
    shutil.rmtree(config_dir / 'mcp')
    assert collect_extension_paths({'roles': {'a': {}}}, str(config_dir)) == []


def test_absolute_paths_are_not_packed(config_dir):
    shutil.rmtree(config_dir / 'mcp')
    config = {'roles': {'a': {'skills': ['/opt/shared-skills/x']}}}
    assert collect_extension_paths(config, str(config_dir)) == []


def test_missing_relative_path_raises_with_role_and_path(config_dir):
    config = {'roles': {'tester': {'skills': ['skills/nope']}}}
    with pytest.raises(ExtensionBundleError, match=r"tester.*skills/nope"):
        collect_extension_paths(config, str(config_dir))


def test_path_leaving_the_config_folder_raises(config_dir):
    config = {'roles': {'tester': {'plugins': ['../other/plugin']}}}
    with pytest.raises(ExtensionBundleError, match=r"tester.*\.\./other/plugin"):
        collect_extension_paths(config, str(config_dir))


def test_a_path_inside_a_collected_folder_is_not_listed_twice(config_dir):
    # mcp/ is always shipped, so an MCP arg naming a script in it must not
    # put that script into the archive a second time.
    # 'mcp-tools' sorts between 'mcp' and 'mcp/deploy.py'.
    (config_dir / 'mcp-tools').mkdir()
    (config_dir / 'mcp-tools' / 'helper.py').write_text('')
    config = {'roles': {'a': {'mcp_servers': {'deploy': {'command': 'python3',
                                                         'args': ['mcp/deploy.py', 'mcp-tools']}}},
                        'b': {'skills': ['skills/commit']}}}
    assert collect_extension_paths(config, str(config_dir)) == ['mcp', 'mcp-tools', 'skills/commit']


def test_the_config_file_itself_is_not_collected(config_dir):
    # The pod gets channelmaster.yaml through its own mount; packing it would
    # make the entrypoint's tar try to overwrite that mount.
    (config_dir / _CONFIG_FILE_NAME).write_text('roles: {}\n')
    config = {'roles': {'a': {'mcp_servers': {'cfg': {'command': 'python3',
                                                      'args': ['mcp/deploy.py', './channelmaster.yaml']}}}}}
    assert collect_extension_paths(config, str(config_dir)) == ['mcp']


# Building the archive

def test_bundle_round_trips_the_tree(config_dir, tmp_path):
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    size = build_bundle(str(config_dir), ['skills/commit', 'mcp'], str(archive))
    assert size == archive.stat().st_size
    out = tmp_path / 'out'
    with tarfile.open(archive) as tar:
        tar.extractall(out, filter='data')
    assert _files_under(out) == {'skills/commit/SKILL.md': '# Commit skill\n',
                                 'mcp/deploy.py': 'print("deploy")\n'}


def test_same_tree_gives_the_same_bytes(config_dir, tmp_path):
    first = tmp_path / 'first.tar.gz'
    second = tmp_path / 'second.tar.gz'
    build_bundle(str(config_dir), ['skills/commit', 'mcp'], str(first))
    # A later checkout of the same files has other mtimes; the archive must
    # not change, or every deploy would rewrite the ConfigMap.
    later = (config_dir / 'mcp' / 'deploy.py').stat().st_mtime + 3600
    for path in (config_dir / 'mcp' / 'deploy.py', config_dir / 'skills' / 'commit' / 'SKILL.md'):
        os.utime(path, (later, later))
    build_bundle(str(config_dir), ['skills/commit', 'mcp'], str(second))
    assert first.read_bytes() == second.read_bytes()
    with tarfile.open(first) as tar:
        assert all(member.uname == '' and member.gname == '' for member in tar.getmembers())


def test_a_symlink_inside_the_config_folder_is_packed_as_content(config_dir, tmp_path):
    # A listed folder that is itself a link, and a file link below a listed folder.
    (config_dir / 'shared' / 'helper').mkdir(parents=True)
    (config_dir / 'shared' / 'helper' / 'SKILL.md').write_text('# Shared skill\n')
    (config_dir / 'skills' / 'linked').symlink_to(os.path.join('..', 'shared', 'helper'))
    (config_dir / 'mcp' / 'util.py').symlink_to(os.path.join('..', 'tools', 'extra.py'))
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    build_bundle(str(config_dir), ['mcp', 'skills/linked'], str(archive))
    with tarfile.open(archive) as tar:
        assert not [member.name for member in tar.getmembers() if member.issym() or member.islnk()]
        assert tar.getmember('skills/linked').isdir()
        assert tar.extractfile('skills/linked/SKILL.md').read() == b'# Shared skill\n'
        assert tar.extractfile('mcp/util.py').read() == b'print("extra")\n'


@pytest.mark.parametrize('link', ['mcp', 'skills/commit/outside.md'])
def test_a_symlink_leaving_the_config_folder_raises(config_dir, tmp_path, link):
    outside = tmp_path / 'elsewhere'
    outside.mkdir()
    (outside / 'outside.md').write_text('# Outside\n')
    link_path = config_dir / link
    if link_path.is_dir():
        shutil.rmtree(link_path)
    link_path.symlink_to(outside)
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    pattern = f"{re.escape(link)}.*{re.escape(str(outside.resolve()))}.*not inside the config folder"
    with pytest.raises(ExtensionBundleError, match=pattern):
        build_bundle(str(config_dir), ['mcp', 'skills/commit'], str(archive))
    assert not archive.exists()


def test_a_dangling_symlink_raises(config_dir, tmp_path):
    (config_dir / 'skills' / 'commit' / 'gone.md').symlink_to('no-such-file.md')
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    with pytest.raises(ExtensionBundleError, match=r"skills/commit/gone\.md.*no-such-file\.md.*does not exist"):
        build_bundle(str(config_dir), ['skills/commit'], str(archive))
    assert not archive.exists()


def test_a_symlink_to_a_folder_holding_it_raises(config_dir, tmp_path):
    # Packing link contents would follow this link forever.
    (config_dir / 'skills' / 'commit' / 'again').symlink_to('.')
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    with pytest.raises(ExtensionBundleError, match=r"skills/commit/again.*folder that holds it"):
        build_bundle(str(config_dir), ['skills/commit'], str(archive))
    assert not archive.exists()


def test_empty_bundle_writes_no_file(config_dir, tmp_path):
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    assert build_bundle(str(config_dir), [], str(archive)) == 0
    assert not archive.exists()


def test_oversized_bundle_raises_with_size_and_limit(config_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(extension_bundle, 'CONFIGMAP_MAX_BYTES', 1)
    archive = tmp_path / 'a.tar.gz'
    with pytest.raises(ExtensionBundleError, match='ConfigMap') as excinfo:
        build_bundle(str(config_dir), ['skills/commit'], str(archive))
    assert 'limit of 1 bytes' in str(excinfo.value)
    assert not archive.exists()


def test_bundle_without_the_configmap_limit_keeps_an_oversized_archive(config_dir, tmp_path, monkeypatch):
    # The docker deploy only checks the files: nothing ships in a ConfigMap there.
    monkeypatch.setattr(extension_bundle, 'CONFIGMAP_MAX_BYTES', 1)
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    size = build_bundle(str(config_dir), ['skills/commit'], str(archive), enforce_configmap_limit=False)
    assert size > 1 and archive.exists()


def test_largest_archive_base64_encoded_fits_the_annotation_limit():
    # Client-side `kubectl apply` stores the ConfigMap as JSON in the
    # last-applied-configuration annotation. kustomize writes the archive's
    # base64 in lines of 70 characters, and JSON escapes each newline as `\n`.
    # Rebuild that value here, independently of the module's formula, and add
    # the rest of the manifest as measured from `kubectl kustomize` output.
    encoded = base64.b64encode(bytes(extension_bundle.CONFIGMAP_MAX_BYTES)).decode()
    lines = [encoded[start:start + _KUSTOMIZE_BASE64_LINE_LENGTH]
             for start in range(0, len(encoded), _KUSTOMIZE_BASE64_LINE_LENGTH)]
    # A trailing newline too, so the estimate errs on the large side.
    annotation_value = json.dumps('\n'.join(lines) + '\n')
    total = len(annotation_value) + _MEASURED_NON_ARCHIVE_ANNOTATION_BYTES
    assert total <= extension_bundle.ANNOTATION_MAX_BYTES
    assert _MEASURED_NON_ARCHIVE_ANNOTATION_BYTES <= extension_bundle.MANIFEST_ALLOWANCE_BYTES


# Command line

def test_cli_exits_1_and_names_the_missing_path(config_dir, tmp_path):
    config = {'roles': {'tester': {'skills': ['skills/nope']}}}
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump(config))
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    result = _run_cli(config_dir, archive)
    assert result.returncode == 1 and 'skills/nope' in result.stderr
    assert not archive.exists()


def test_cli_packs_the_referenced_files(config_dir, tmp_path):
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump(TESTER_CONFIG))
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    result = _run_cli(config_dir, archive)
    assert result.returncode == 0, result.stderr
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert {'mcp/deploy.py', 'plugins/reporter/plugin.json', 'skills/commit/SKILL.md',
            'tools/extra.py'} <= set(names)


def test_cli_with_nothing_to_pack_exits_0_without_a_file(tmp_path):
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump({'roles': {'a': {}}}))
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    result = _run_cli(config_dir, archive)
    assert result.returncode == 0, result.stderr
    assert not archive.exists()
