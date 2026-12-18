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

from channelmaster import config_paths, extension_bundle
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


def _mcp_config(*args):
    return {'roles': {'tester': {'mcp_servers': {'deploy': {'command': 'python3', 'args': list(args)}}}}}


def test_an_mcp_arg_leaving_the_config_folder_raises_with_role_server_and_arg(config_dir):
    # It exists on the host, but neither backend can serve it from the config folder.
    (config_dir.parent / 'shared').mkdir()
    (config_dir.parent / 'shared' / 'deploy.py').write_text('')
    with pytest.raises(ExtensionBundleError, match=r"tester.*mcp_servers\.deploy.*\.\./shared/deploy\.py.*leaves"):
        collect_extension_paths(_mcp_config('../shared/deploy.py'), str(config_dir))


def test_a_missing_mcp_arg_under_the_mcp_folder_raises_with_role_server_and_arg(config_dir):
    with pytest.raises(ExtensionBundleError, match=r"tester.*mcp_servers\.deploy.*mcp/deplyo\.py.*not found"):
        collect_extension_paths(_mcp_config('mcp/deplyo.py'), str(config_dir))


def test_other_missing_mcp_args_stay_plain_arguments(config_dir):
    shutil.rmtree(config_dir / 'mcp')
    config = _mcp_config('../nowhere.py', 'serve', '--port', '8080', 'tools/missing.py')
    assert collect_extension_paths(config, str(config_dir)) == []


def test_absolute_plugin_paths_and_mcp_args_are_not_packed(config_dir):
    shutil.rmtree(config_dir / 'mcp')
    config = {'roles': {'a': {'plugins': ['/opt/shared-plugins/standup'],
                              'mcp_servers': {'github': {'command': 'node',
                                                         'args': ['/opt/mcp/github/index.js']}}}}}
    assert collect_extension_paths(config, str(config_dir)) == []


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


def test_empty_bundle_removes_an_archive_already_there(config_dir, tmp_path):
    # "Exit 0 and no file" must hold even where an earlier run left an archive.
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    archive.write_bytes(b'archive from an earlier run')
    assert build_bundle(str(config_dir), [], str(archive)) == 0
    assert not archive.exists()


def test_oversized_bundle_raises_with_size_and_limit(config_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(extension_bundle, 'CONFIGMAP_MAX_BYTES', 1)
    archive = tmp_path / 'a.tar.gz'
    with pytest.raises(ExtensionBundleError, match='ConfigMap') as excinfo:
        build_bundle(str(config_dir), ['skills/commit'], str(archive))
    assert re.search(r'is \d+ bytes', str(excinfo.value))
    assert 'limit of 1 bytes' in str(excinfo.value)
    assert not archive.exists()


# Mode bits as the deploying host may have them, and as the archive must store them.
_SETUID_EXECUTABLE_MODE = 0o4755
_PRIVATE_FILE_MODE = 0o600
_PRIVATE_EXECUTABLE_MODE = 0o700
_SETGID_GROUP_WRITABLE_DIR_MODE = 0o2775
_STORED_FILE_MODE = 0o644
_STORED_EXECUTABLE_MODE = 0o755
_STORED_DIR_MODE = 0o755


def test_member_modes_do_not_depend_on_the_deploying_host(config_dir, tmp_path):
    mcp = config_dir / 'mcp'
    (mcp / 'setuid.py').write_text('')
    (mcp / 'setuid.py').chmod(_SETUID_EXECUTABLE_MODE)
    (mcp / 'run.sh').write_text('')
    (mcp / 'run.sh').chmod(_PRIVATE_EXECUTABLE_MODE)
    (mcp / 'deploy.py').chmod(_PRIVATE_FILE_MODE)
    (mcp / 'shared').mkdir()
    (mcp / 'shared').chmod(_SETGID_GROUP_WRITABLE_DIR_MODE)
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    build_bundle(str(config_dir), ['mcp'], str(archive))
    with tarfile.open(archive) as tar:
        modes = {member.name: member.mode for member in tar.getmembers()}
    assert modes == {'mcp': _STORED_DIR_MODE,
                     'mcp/deploy.py': _STORED_FILE_MODE,
                     'mcp/run.sh': _STORED_EXECUTABLE_MODE,
                     'mcp/setuid.py': _STORED_EXECUTABLE_MODE,
                     'mcp/shared': _STORED_DIR_MODE}


@pytest.mark.parametrize('link', [False, True])
def test_a_named_pipe_in_the_tree_raises(config_dir, tmp_path, link):
    # Root would recreate it in the pod; only files and folders belong in an extension.
    pipe = config_dir / 'skills' / 'commit' / 'pipe'
    if link:
        os.mkfifo(config_dir / 'tools' / 'pipe')
        pipe.symlink_to(os.path.join('..', '..', 'tools', 'pipe'))
    else:
        os.mkfifo(pipe)
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    with pytest.raises(ExtensionBundleError, match=r"skills/commit/pipe.*not a regular file or folder"):
        build_bundle(str(config_dir), ['skills/commit'], str(archive))
    assert not archive.exists()


def test_pycache_folders_are_not_packed(config_dir, tmp_path):
    # Running a server script on the host must not change the archive.
    before = tmp_path / 'before.tar.gz'
    build_bundle(str(config_dir), ['mcp'], str(before))
    (config_dir / 'mcp' / '__pycache__').mkdir()
    (config_dir / 'mcp' / '__pycache__' / 'deploy.cpython-312.pyc').write_bytes(b'compiled')
    # A dangling link in there is never looked at either.
    (config_dir / 'mcp' / '__pycache__' / 'gone.pyc').symlink_to('no-such-file')
    after = tmp_path / 'after.tar.gz'
    build_bundle(str(config_dir), ['mcp'], str(after))
    assert before.read_bytes() == after.read_bytes()


@pytest.mark.parametrize('config, pattern', [
    ({'roles': {'tester': {'skills': 'skills/commit'}}}, r"tester.*skills must be a list"),
    ({'roles': {'tester': {'plugins': 'plugins/reporter'}}}, r"tester.*plugins must be a list"),
    ({'roles': ['tester']}, r"roles must be a mapping"),
    ({'roles': {'tester': ['skills/commit']}}, r"role 'tester' must be a mapping"),
    ({'roles': {'tester': None}}, r"role 'tester' must be a mapping"),
    ({'roles': {'tester': {'mcp_servers': ['deploy']}}}, r"tester.*mcp_servers must be a mapping"),
    (['roles'], r"channelmaster\.yaml must hold a mapping")])
def test_wrongly_shaped_config_raises_naming_role_and_field(config_dir, config, pattern):
    with pytest.raises(ExtensionBundleError, match=pattern):
        collect_extension_paths(config, str(config_dir))


@pytest.mark.parametrize('function', [extension_bundle.build_bundle, config_paths.inside_config_dir])
def test_annotations_are_not_evaluated(function):
    """The packer runs under the deploying host's python3, which may be too
    old for `str | None`; deferred annotations keep it importable there."""
    assert all(isinstance(value, str) for value in function.__annotations__.values())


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


def test_the_documented_archive_limit_is_the_real_one():
    with open(os.path.join(_REPO_ROOT, 'configs', 'README.md')) as f:
        assert f"{extension_bundle.CONFIGMAP_MAX_BYTES:,} bytes" in f.read()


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


def test_cli_reports_a_wrongly_shaped_config_without_a_traceback(config_dir, tmp_path):
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump({'roles': {'tester': {'mcp_servers': ['x']}}}))
    result = _run_cli(config_dir, tmp_path / EXTENSIONS_ARCHIVE_NAME)
    assert result.returncode == 1
    assert result.stderr.startswith('error:') and 'Traceback' not in result.stderr


def _run_check(*args):
    return subprocess.run([sys.executable, '-m', 'channelmaster.extension_bundle', '--check', *map(str, args)],
                          cwd=_REPO_ROOT,
                          capture_output=True,
                          text=True)


def _listing(root):
    found = set()
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            found.add(os.path.relpath(os.path.join(dirpath, name), root))
    return found


def test_check_passes_and_writes_nothing(config_dir, tmp_path):
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump(TESTER_CONFIG))
    before = _listing(tmp_path)
    result = _run_check(config_dir)
    assert result.returncode == 0, result.stderr
    assert _listing(tmp_path) == before


@pytest.mark.parametrize('config, missing', [({'roles': {'tester': {'skills': ['skills/nope']}}}, 'skills/nope'),
                                             (_mcp_config('mcp/deplyo.py'), 'mcp/deplyo.py')])
def test_check_exits_1_and_names_a_missing_path(config_dir, config, missing):
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump(config))
    result = _run_check(config_dir)
    assert result.returncode == 1 and missing in result.stderr


def test_check_ignores_what_only_the_k3s_archive_refuses(config_dir):
    """Docker mounts the folder as it is, so links, special files and size are
    no concern of the docker check: a virtualenv in mcp/ links outside the
    folder and works through the bind mount."""
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump(TESTER_CONFIG))
    (config_dir / 'mcp' / '.venv' / 'bin').mkdir(parents=True)
    (config_dir / 'mcp' / '.venv' / 'bin' / 'python3').symlink_to(sys.executable)
    (config_dir / 'mcp' / 'gone.py').symlink_to('no-such-file.py')
    os.mkfifo(config_dir / 'skills' / 'commit' / 'pipe')
    result = _run_check(config_dir)
    assert result.returncode == 0, result.stderr


def test_check_takes_no_archive_path(config_dir, tmp_path):
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump(TESTER_CONFIG))
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    result = _run_check(config_dir, archive)
    assert result.returncode != 0 and not archive.exists()


def test_the_size_limit_cannot_be_switched_off(config_dir, tmp_path):
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump(TESTER_CONFIG))
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    result = subprocess.run([sys.executable, '-m', 'channelmaster.extension_bundle', '--no-size-limit',
                             str(config_dir), str(archive)],
                            cwd=_REPO_ROOT,
                            capture_output=True,
                            text=True)
    assert result.returncode != 0 and not archive.exists()


def test_cli_with_nothing_to_pack_exits_0_without_a_file(tmp_path):
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    (config_dir / _CONFIG_FILE_NAME).write_text(yaml.safe_dump({'roles': {'a': {}}}))
    archive = tmp_path / EXTENSIONS_ARCHIVE_NAME
    result = _run_cli(config_dir, archive)
    assert result.returncode == 0, result.stderr
    assert not archive.exists()
