"""Tests for the bash helpers in deploy/common.sh.

Each test sources common.sh in a fresh bash and calls one helper. kubectl,
bao and curl are replaced by stand-ins on PATH that record their argv and
stdin, so the tests run offline and can check that no secret is passed as
an argument (argv is readable by every process on the host). The extension
bundle tests put the test interpreter on PATH as python3 instead.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import textwrap

import pytest
import yaml

from channelmaster.extension_bundle import EXTENSIONS_ARCHIVE_NAME

_REPO_ROOT = os.path.join(os.path.dirname(__file__), '..')
_COMMON_SH = os.path.abspath(os.path.join(_REPO_ROOT, 'deploy', 'common.sh'))

ROOT_TOKEN = 'bao-root-token-sample'
AGENT_TOKEN = 'tt_live_sample_agent_token'


def _stand_in(bin_dir, name, body):
    """A stand-in program: appends its argv and its exact stdin as one JSON
    line to <bin_dir>/<name>.log, then runs `body` with that stdin saved in
    the file "$stdin_file"."""
    path = bin_dir / name
    path.write_text(textwrap.dedent(f'''\
        #!/bin/bash
        stdin_file=$(mktemp)
        cat > "$stdin_file"
        python3 -c 'import json, sys; print(json.dumps({{"argv": sys.argv[2:], "stdin": open(sys.argv[1]).read()}}))' \\
            "$stdin_file" "$@" >> "{bin_dir}/{name}.log"
        {body}
    '''))
    path.chmod(0o755)
    return path


def _calls(bin_dir, name):
    log = bin_dir / f'{name}.log'
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def _run(script, bin_dir, env=None):
    full_env = {'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'HOME': str(bin_dir)}
    full_env.update(env or {})
    return subprocess.run(['bash', '-c', f'source "{_COMMON_SH}"\n{script}'],
                          capture_output=True, text=True, env=full_env)


@pytest.fixture
def bin_dir(tmp_path):
    directory = tmp_path / 'bin'
    directory.mkdir()
    return directory


@pytest.fixture
def fake_cluster(bin_dir):
    """kubectl runs the `exec ... --` command locally; bao records its env."""
    # `kubectl -n NS exec -i POD -- cmd...`: drop everything up to `--`.
    _stand_in(bin_dir, 'kubectl', '''
        while [ "$1" != "--" ]; do shift; done; shift
        "$@" < "$stdin_file"
    ''')
    _stand_in(bin_dir, 'bao', f'echo "BAO_TOKEN=$BAO_TOKEN BAO_ADDR=$BAO_ADDR" >> "{bin_dir}/bao.env"')
    return {'BAO_NS': 'openbao', 'BAO_POD': 'openbao-0', 'BAO_BIN': str(bin_dir / 'bao'),
            'BAO_ROOT_TOKEN': ROOT_TOKEN, 'EXISTING_BAO_PORT': '8200'}


def test_bao_exec_stdin_passes_the_root_token_on_stdin_only(bin_dir, fake_cluster):
    result = _run(f'printf %s "{AGENT_TOKEN}" | bao_exec_stdin kv put secret/x tt_token=-',
                  bin_dir, fake_cluster)
    assert result.returncode == 0, result.stderr

    bao = _calls(bin_dir, 'bao')
    assert [c['argv'] for c in bao] == [['kv', 'put', 'secret/x', 'tt_token=-']]
    # The value piped in arrives on bao's stdin, after the token line was taken off.
    assert bao[0]['stdin'] == AGENT_TOKEN
    assert (bin_dir / 'bao.env').read_text().strip() == \
        f'BAO_TOKEN={ROOT_TOKEN} BAO_ADDR=http://127.0.0.1:8200'
    for call in _calls(bin_dir, 'kubectl') + bao:
        assert not any(ROOT_TOKEN in arg or AGENT_TOKEN in arg for arg in call['argv']), call


def test_bao_exec_runs_with_empty_stdin(bin_dir, fake_cluster):
    result = _run('bao_exec secrets enable -path=secret kv-v2', bin_dir, fake_cluster)
    assert result.returncode == 0, result.stderr
    bao = _calls(bin_dir, 'bao')
    assert bao == [{'argv': ['secrets', 'enable', '-path=secret', 'kv-v2'], 'stdin': ''}]


def test_verify_agent_identity_sends_the_token_in_a_header_on_stdin(bin_dir):
    me = json.dumps({'data': {'username': 'tt-dev', 'display_name': 'Dev'}})
    # Not a recording stand-in: those read stdin, which here is the script's own input. step() sleeps 0.3 s.
    (bin_dir / 'sleep').write_text('#!/bin/bash\nexit 0\n')
    (bin_dir / 'sleep').chmod(0o755)
    _stand_in(bin_dir, 'curl', f"echo '{me}'")
    script = f'''
        ROLES=tt-dev; TT_URL=https://toptic.example/api/v1
        declare -A TOKENS=([tt-dev]="{AGENT_TOKEN}") USERNAMES=() TOKEN_SOURCE=()
        verify_agent_identity
        echo "resolved=${{USERNAMES[tt-dev]}}"
    '''
    result = _run(script, bin_dir)
    assert result.returncode == 0, result.stderr
    assert 'resolved=tt-dev' in result.stdout

    [call] = _calls(bin_dir, 'curl')
    assert not any(AGENT_TOKEN in arg for arg in call['argv'])
    assert '@-' in call['argv']
    assert call['stdin'] == f'Authorization: Bearer {AGENT_TOKEN}\n'


@pytest.mark.parametrize('value', ['plain', 'Jane Doe #1', 'cost $HOME', 'a=b c', ''])
def test_env_line_single_quotes_the_value(bin_dir, value):
    result = _run(f'env_line KEY {shlex.quote(value)}', bin_dir)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"KEY='{value}'\n"


def test_env_line_refuses_a_value_with_a_single_quote(bin_dir):
    result = _run('env_line CHANNELMASTER_GIT_USER_NAME "Jane O\'Neil"', bin_dir)
    assert result.returncode != 0
    # Nothing reaches stdout, which is the .env file being written.
    assert result.stdout == ''
    assert 'single quote' in result.stderr


@pytest.mark.parametrize('value', ["Jane O'Neil", 'key: value', 'a # b', "''", 'plain'])
def test_yaml_single_quoted_round_trips(bin_dir, value):
    result = _run(f'yaml_single_quoted {shlex.quote(value)}', bin_dir)
    assert result.returncode == 0, result.stderr
    assert yaml.safe_load(result.stdout) == value


# Extension bundle

@pytest.fixture
def pyyaml_python3(bin_dir):
    """`python3` on the helper's PATH is the interpreter running these tests,
    which has PyYAML; the system python3 the PATH would otherwise find may not."""
    path = bin_dir / 'python3'
    path.write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
    path.chmod(0o755)
    return path


def _extension_config(tmp_path, skills):
    """A config folder holding skills/commit whose one role lists `skills`,
    and an empty overlay folder."""
    config_dir = tmp_path / 'config'
    skill_dir = config_dir / 'skills' / 'commit'
    skill_dir.mkdir(parents=True)
    (skill_dir / 'SKILL.md').write_text('# Commit skill\n')
    (config_dir / 'channelmaster.yaml').write_text(yaml.safe_dump({'roles': {'tester': {'skills': skills}}}))
    overlay = tmp_path / 'overlay'
    overlay.mkdir()
    return config_dir, overlay


def _prepare(config_dir, overlay, bin_dir):
    return _run(f'prepare_extension_bundle {shlex.quote(str(config_dir))} {shlex.quote(str(overlay))}', bin_dir)


def test_prepare_extension_bundle_writes_the_archive(bin_dir, pyyaml_python3, tmp_path):
    config_dir, overlay = _extension_config(tmp_path, ['skills/commit'])
    result = _prepare(config_dir, overlay, bin_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (overlay / EXTENSIONS_ARCHIVE_NAME).exists()
    with tarfile.open(overlay / EXTENSIONS_ARCHIVE_NAME) as tar:
        assert 'skills/commit/SKILL.md' in tar.getnames()


def test_prepare_extension_bundle_removes_a_stale_archive(bin_dir, pyyaml_python3, tmp_path):
    config_dir, overlay = _extension_config(tmp_path, [])
    (overlay / EXTENSIONS_ARCHIVE_NAME).write_bytes(b'archive from an earlier deploy')
    result = _prepare(config_dir, overlay, bin_dir)
    assert result.returncode == 0 and not (overlay / EXTENSIONS_ARCHIVE_NAME).exists(), result.stdout + result.stderr


def test_prepare_extension_bundle_fails_on_a_missing_file(bin_dir, pyyaml_python3, tmp_path):
    config_dir, overlay = _extension_config(tmp_path, ['skills/nope'])
    result = _prepare(config_dir, overlay, bin_dir)
    assert result.returncode != 0 and 'skills/nope' in result.stdout + result.stderr
    assert not (overlay / EXTENSIONS_ARCHIVE_NAME).exists()


def _check(config_dir, bin_dir, scratch):
    # TMPDIR points any temporary file at a folder the test can look into
    # afterwards: the check writes nothing, not even there.
    return _run(f'check_extensions {shlex.quote(str(config_dir))}', bin_dir, {'TMPDIR': str(scratch)})


@pytest.fixture
def scratch(tmp_path):
    directory = tmp_path / 'scratch'
    directory.mkdir()
    return directory


def test_check_extensions_passes_and_leaves_no_file(bin_dir, pyyaml_python3, tmp_path, scratch):
    config_dir, _ = _extension_config(tmp_path, ['skills/commit'])
    result = _check(config_dir, bin_dir, scratch)
    assert result.returncode == 0, result.stdout + result.stderr
    assert list(scratch.iterdir()) == []
    assert sorted(os.listdir(config_dir)) == ['channelmaster.yaml', 'skills']


def test_check_extensions_fails_and_names_a_missing_path(bin_dir, pyyaml_python3, tmp_path, scratch):
    config_dir, _ = _extension_config(tmp_path, ['skills/nope'])
    result = _check(config_dir, bin_dir, scratch)
    assert result.returncode != 0 and 'skills/nope' in result.stdout + result.stderr
    assert list(scratch.iterdir()) == []


def test_check_extensions_passes_a_virtualenv_in_the_mcp_folder(bin_dir, pyyaml_python3, tmp_path, scratch):
    """Docker serves the folder through its bind mount, so links leaving it
    (a virtualenv's python) or dangling are no reason to stop that deploy."""
    config_dir, _ = _extension_config(tmp_path, ['skills/commit'])
    venv_bin = config_dir / 'mcp' / '.venv' / 'bin'
    venv_bin.mkdir(parents=True)
    (venv_bin / 'python3').symlink_to(sys.executable)
    (venv_bin / 'gone').symlink_to('no-such-file')
    result = _check(config_dir, bin_dir, scratch)
    assert result.returncode == 0, result.stdout + result.stderr


def test_check_extensions_fails_on_a_misspelt_mcp_script(bin_dir, pyyaml_python3, tmp_path, scratch):
    config_dir, _ = _extension_config(tmp_path, [])
    (config_dir / 'mcp').mkdir()
    (config_dir / 'channelmaster.yaml').write_text(yaml.safe_dump(
        {'roles': {'tester': {'mcp_servers': {'deploy': {'command': 'python3', 'args': ['mcp/deplyo.py']}}}}}))
    result = _check(config_dir, bin_dir, scratch)
    assert result.returncode != 0 and 'mcp/deplyo.py' in result.stdout + result.stderr


def test_check_extensions_does_not_apply_the_configmap_size_limit(bin_dir, pyyaml_python3, tmp_path, scratch):
    """Docker mounts the config folder; only k3s ships the archive in a ConfigMap."""
    from channelmaster.extension_bundle import CONFIGMAP_MAX_BYTES
    config_dir, overlay = _extension_config(tmp_path, ['skills/commit'])
    # Random bytes do not compress, so the archive ends up over the limit.
    (config_dir / 'skills' / 'commit' / 'data.bin').write_bytes(os.urandom(CONFIGMAP_MAX_BYTES + 1))

    assert _prepare(config_dir, overlay, bin_dir).returncode != 0
    result = _check(config_dir, bin_dir, scratch)
    assert result.returncode == 0, result.stdout + result.stderr
    assert list(scratch.iterdir()) == []


def test_archive_name_matches_the_packer(bin_dir):
    # deploy/k8s.sh names the ConfigMap entry after the file the packer writes.
    result = _run('printf %s "$EXTENSIONS_ARCHIVE_NAME"', bin_dir)
    assert result.returncode == 0, result.stderr
    assert result.stdout == EXTENSIONS_ARCHIVE_NAME


# The k8s overlay

_ALL_CONFIGS = sorted(
    name for name in os.listdir(os.path.join(_REPO_ROOT, 'configs'))
    if os.path.isfile(os.path.join(_REPO_ROOT, 'configs', name, 'channelmaster.yaml'))
)


def _listed_files(kustomization):
    """Every file a generator in the kustomization reads, relative to the overlay."""
    listed = []
    for generator in kustomization.get('secretGenerator', []) + kustomization.get('configMapGenerator', []):
        for entry in generator.get('files') or []:
            listed.append(entry.split('=', 1)[-1])
    return listed


@pytest.fixture
def k8s_deploy(bin_dir, pyyaml_python3, tmp_path):
    """Runs deploy/k8s.sh on a config in a scratch copy of the repo, with kubectl, docker, sudo,
    curl and ssh replaced by stand-ins that succeed, and returns the overlay folder it generated.
    The script stops at nothing but a real cluster, so everything up to `kubectl apply` is real."""
    repo = tmp_path / 'repo'
    repo.mkdir()
    for name in ('deploy', 'toptic_mcp', 'channelmaster', 'configs', 'docker', 'BRANDING', 'VERSION'):
        source = os.path.join(_REPO_ROOT, name)
        if os.path.isdir(source):
            subprocess.run(['cp', '-r', source, str(repo / name)], check=True)
        else:
            subprocess.run(['cp', source, str(repo / name)], check=True)
    (repo / 'k8s').mkdir()
    subprocess.run(['cp', '-r', os.path.join(_REPO_ROOT, 'k8s', 'base'), str(repo / 'k8s' / 'base')], check=True)

    for name in ('kubectl', 'docker', 'sudo', 'ssh-keyscan'):
        _stand_in(bin_dir, name, 'exit 0')
    _stand_in(bin_dir, 'curl', 'echo \'{"data": {"username": "bot", "display_name": "Bot"}}\'')
    # Configs with repos generate a deploy key and test it against each git host
    _stand_in(bin_dir, 'ssh', 'echo "Welcome to the stand-in git host"')

    def run(config):
        with open(repo / 'configs' / config / 'channelmaster.yaml') as f:
            roles = (yaml.safe_load(f) or {}).get('roles', {})
        env = {'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'HOME': str(tmp_path)}
        overlay = repo / 'k8s' / 'overlays' / config
        if any(role.get('repos') for role in roles.values()):
            # A deploy key from an earlier run: a new one stops the script at a "press enter" prompt
            # that its readline-based URL prompt has already swallowed the input for.
            overlay.mkdir(parents=True)
            subprocess.run(['ssh-keygen', '-t', 'ed25519', '-N', '', '-q', '-f', str(overlay / 'id_ed25519')],
                           check=True)
        for role in roles:
            env['TT_TOKEN_' + role.upper().replace('-', '_')] = 'tt_live_sample_token'
        # Empty lines answer the URL prompt (its default is kept)
        result = subprocess.run(['bash', str(repo / 'deploy' / 'k8s.sh'), f'configs/{config}'],
                                input='\n' * 8, capture_output=True, text=True, env=env, cwd=repo)
        return result, overlay

    return run


@pytest.mark.parametrize('config', _ALL_CONFIGS)
def test_k8s_overlay_has_every_file_its_kustomization_lists(k8s_deploy, config):
    result, overlay = k8s_deploy(config)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr
    kustomization = yaml.safe_load((overlay / 'kustomization.yaml').read_text())
    missing = [name for name in _listed_files(kustomization) if not (overlay / name).is_file()]
    assert missing == []


@pytest.mark.skipif(shutil.which('kubectl') is None, reason='needs a real kubectl to render the overlay')
@pytest.mark.parametrize('config', _ALL_CONFIGS)
def test_k8s_overlay_renders_with_kubectl(k8s_deploy, config):
    real_kubectl = shutil.which('kubectl')
    result, overlay = k8s_deploy(config)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr
    rendered = subprocess.run([real_kubectl, 'kustomize', str(overlay)], capture_output=True, text=True)
    assert rendered.returncode == 0, rendered.stderr


def test_k8s_overlay_of_a_config_without_repos_ships_empty_ssh_files(k8s_deploy):
    """The git-ssh-keys secret is mounted as required, so it must exist even with nothing to put in it."""
    result, overlay = k8s_deploy('extensions-example')
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr
    assert (overlay / 'known_hosts').read_text() == ''
    assert (overlay / 'ssh_config').read_text() == ''


# ── Docker redeploy: the container must run the image just built ─────────────

BUILT_IMAGE_ID = 'sha256:' + 'a' * 64
OLD_IMAGE_ID = 'sha256:' + 'b' * 64
CONTAINER_ID = 'c0ffee'


def _fake_docker(bin_dir, running_image_id, container_id=CONTAINER_ID):
    """docker knows one built image and one container of the compose service."""
    _stand_in(bin_dir, 'docker', f'''
        case "$1 $2" in
            "image inspect") echo "{BUILT_IMAGE_ID}" ;;
            "compose ps") echo "{container_id}" ;;
            "inspect {CONTAINER_ID}") echo "{running_image_id}" ;;
            *) exit 1 ;;
        esac
    ''')


def _verify(bin_dir):
    return _run('verify_container_runs_image tt-channelmaster:latest channelmaster', bin_dir)


def test_verify_container_passes_when_it_runs_the_built_image(bin_dir):
    _fake_docker(bin_dir, BUILT_IMAGE_ID)
    result = _verify(bin_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ['compose', 'ps', '-q', 'channelmaster'] in [call['argv'] for call in _calls(bin_dir, 'docker')]


def test_verify_container_fails_loudly_when_the_old_image_still_runs(bin_dir):
    """Task 127: the redeploy built 0.2.1 and restarted the 0.2.0 image under "deploy complete"."""
    _fake_docker(bin_dir, OLD_IMAGE_ID)
    result = _verify(bin_dir)
    assert result.returncode == 1
    assert 'does NOT run the image just built' in result.stdout
    assert BUILT_IMAGE_ID in result.stdout
    assert OLD_IMAGE_ID in result.stdout


def test_verify_container_fails_when_no_container_came_up(bin_dir):
    _fake_docker(bin_dir, BUILT_IMAGE_ID, container_id='')
    result = _verify(bin_dir)
    assert result.returncode == 1
    assert "Can't check the deploy" in result.stdout


def test_compose_service_uses_the_image_the_deploy_builds_and_checks():
    """The tag is written in two files; if they drift apart, every redeploy fails its check (or, without the
    check, runs the old image again)."""
    with open(os.path.join(_REPO_ROOT, 'docker', 'docker-compose.yml')) as compose_file:
        service = yaml.safe_load(compose_file)['services']['channelmaster']
    with open(os.path.join(_REPO_ROOT, 'deploy', 'docker.sh')) as deploy_file:
        deploy_script = deploy_file.read()
    assert f'IMAGE_TAG="{service["image"]}"' in deploy_script
    assert 'build_docker_image "$IMAGE_TAG"' in deploy_script
    assert 'verify_container_runs_image "$IMAGE_TAG" channelmaster || exit 1' in deploy_script
    assert 'build' in service
