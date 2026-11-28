"""Smoke tests for the ttcm CLI dispatcher.

Only exercises arg parsing, help text, and clearly-erroring paths — the
deploy and observe commands need a real docker/kubectl to actually run.
"""
import os
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
TTCM = REPO_ROOT / 'bin' / 'ttcm'


def _run(*args, stdin=None, env=None):
    full_env = os.environ.copy()
    # Isolate any user token store.
    full_env.setdefault('XDG_CONFIG_HOME', '/nonexistent-test-xdg')
    if env:
        full_env.update(env)
    return subprocess.run(
        [str(TTCM), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=full_env,
    )


def test_executable_and_help():
    assert TTCM.exists(), "bin/ttcm missing"
    assert os.access(TTCM, os.X_OK), "bin/ttcm not executable"
    result = _run('--help')
    assert result.returncode == 0
    assert 'ttcm — tt-channelmaster CLI' in result.stdout
    assert 'ttcm docker' in result.stdout
    assert 'ttcm k8s' in result.stdout


def test_version():
    result = _run('--version')
    assert result.returncode == 0
    assert result.stdout.strip(), "version output was empty"


def test_unknown_command_errors():
    result = _run('nosuchcmd')
    assert result.returncode == 2
    assert 'unknown command' in result.stderr


def test_k8s_mount_flag_rejected():
    result = _run('k8s', '--mount', '/tmp', 'configs/minimal')
    assert result.returncode == 2
    assert '--mount is docker-only' in result.stderr


def test_observe_with_unknown_profile_errors_cleanly(tmp_path):
    # Use a deliberately nonexistent profile so the test works whether or
    # not a real deployment is live on the developer's cluster.
    result = _run('logs', '--profile', 'tt-cli-test-no-such-profile',
                  env={'XDG_CONFIG_HOME': str(tmp_path)})
    assert result.returncode == 1
    assert ('profile' in result.stderr.lower()
            or 'no channelmaster' in result.stderr.lower())


def test_token_subcommand_delegates_to_module(tmp_path):
    """`ttcm token list` should shell out to python -m channelmaster.user_store."""
    result = _run('token', 'list', env={'XDG_CONFIG_HOME': str(tmp_path)})
    assert result.returncode == 0
    assert 'No stored tokens.' in result.stdout


def test_token_set_and_get_via_cli(tmp_path):
    xdg = str(tmp_path)
    set_result = _run('token', 'set', 'myprofile', 'myrole',
                      stdin='tt_live_abc\n',
                      env={'XDG_CONFIG_HOME': xdg})
    assert set_result.returncode == 0, set_result.stderr

    list_result = _run('token', 'list', env={'XDG_CONFIG_HOME': xdg})
    assert list_result.returncode == 0
    assert 'myprofile:' in list_result.stdout
    assert 'myrole' in list_result.stdout


def test_status_prints_both_backends():
    result = _run('status')
    assert result.returncode == 0
    assert 'docker' in result.stdout
    assert 'k8s' in result.stdout


def test_docker_help_mentions_mount():
    result = _run('docker', '--help')
    assert result.returncode == 0
    assert '--mount' in result.stdout


def test_k8s_help_notes_no_mount():
    result = _run('k8s', '--help')
    assert result.returncode == 0
    assert '--mount is not supported' in result.stdout


def test_observe_does_not_inject_empty_arg_when_no_extra_args():
    """Observe commands with no trailing args must not pass a bogus empty
    string to docker compose / kubectl. Using a nonexistent profile routes
    through the same EXTRA_ARGS dispatcher and exits with a clear error
    before any backend exec.
    """
    result = _run('logs', '--profile', 'tt-cli-test-no-such-profile',
                  env={'XDG_CONFIG_HOME': '/tmp/nonexistent-test'})
    assert result.returncode == 1
    # The bash script exits cleanly via _err — no syntax or arg-expansion
    # error bubbling up (which would show up as exit 2 under `set -u`).
    assert '""' not in result.stderr


def test_explicit_profile_not_running_errors_cleanly():
    result = _run('logs', '--profile', 'nonexistent-profile')
    assert result.returncode == 1
    # Should either error about "no channelmaster" (nothing running) or
    # "profile not found in any running backend" (something running).
    assert 'no channelmaster deployment found' in result.stderr \
        or 'profile' in result.stderr


def test_login_runs_claude_auth_login_in_the_roles_config_dir(tmp_path):
    """`claude login` is no subcommand in current Claude Code: it starts an
    interactive session with "login" as its first prompt. `claude auth login`
    is the sign-in command."""
    record = tmp_path / 'docker-args'
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    fake_docker = fake_bin / 'docker'
    fake_docker.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}"\n')
    fake_docker.chmod(0o755)

    result = _run('docker', 'login', 'assistant', '--profile', 'login-test',
                  env={'PATH': f'{fake_bin}{os.pathsep}{os.environ["PATH"]}'})

    assert result.returncode == 0, result.stderr
    args = record.read_text().split('\n')
    assert args[-4:-1] == ['claude', 'auth', 'login']
    assert 'CLAUDE_CONFIG_DIR=/home/claude/.claude/agents/assistant' in args
