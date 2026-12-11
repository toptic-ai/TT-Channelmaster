"""Tests for SessionManager env building.

_spawn_python must not leak other agents' tokens from os.environ into the
subprocess env. Tests the pure env-building helper in isolation so we don't
need to actually spawn processes.
"""

from channelmaster.session import SessionManager, build_python_env


def test_build_python_env_strips_other_agent_tokens(monkeypatch):
    # Simulate a container where every agent has a token in os.environ.
    monkeypatch.setenv('TT_TOKEN_TT_MANAGER', 'manager-token')
    monkeypatch.setenv('TT_TOKEN_TT_DEVELOPER', 'developer-token')
    monkeypatch.setenv('TT_TOKEN_TT_TESTER', 'tester-token')
    # Unrelated vars that should survive.
    monkeypatch.setenv('PATH', '/usr/bin:/usr/local/bin')
    monkeypatch.setenv('LANG', 'C.UTF-8')

    env = build_python_env(
        agent_name='tt-manager',
        token='manager-token',
        api_url='http://example/api/v1',
    )

    assert env['TOPTIC_TOKEN'] == 'manager-token'
    assert env['TOPTIC_API_URL'] == 'http://example/api/v1'
    # Other agents' tokens must NOT leak in.
    assert 'TT_TOKEN_TT_DEVELOPER' not in env
    assert 'TT_TOKEN_TT_TESTER' not in env
    assert 'TT_TOKEN_TT_MANAGER' not in env
    # Basic shell vars survive.
    assert env['PATH'] == '/usr/bin:/usr/local/bin'
    assert env['LANG'] == 'C.UTF-8'


def test_build_python_env_missing_vars_uses_defaults(monkeypatch):
    # Clear everything to verify defaults are sane.
    for k in list(monkeypatch._setitem):
        pass
    for k in ['PATH', 'LANG', 'TERM', 'USER']:
        monkeypatch.delenv(k, raising=False)
    env = build_python_env(
        agent_name='tt-manager',
        token='tok',
        api_url='http://example/api/v1',
    )
    assert 'PATH' in env
    assert env['TOPTIC_TOKEN'] == 'tok'


def test_build_channels_env_includes_bus_socket_and_agent_name(monkeypatch):
    from channelmaster.session import build_channels_env
    monkeypatch.setenv('PATH', '/usr/bin')
    env = build_channels_env(
        agent_name='tt-manager',
        token='abc123',
        bus_socket='/run/channelmaster/tt-manager.sock',
    )
    assert env['TOPTIC_TOKEN'] == 'abc123'
    assert env['AGENT_NAME'] == 'tt-manager'
    assert env['CHANNELMASTER_BUS_SOCKET'] == '/run/channelmaster/tt-manager.sock'
    assert env['PATH'] == '/usr/bin'


def test_build_channels_env_does_not_leak_other_agents_tokens(monkeypatch):
    from channelmaster.session import build_channels_env
    monkeypatch.setenv('TT_TOKEN_TT_MANAGER', 'manager-tok')
    monkeypatch.setenv('TT_TOKEN_TT_DEVELOPER', 'developer-tok')
    env = build_channels_env(
        agent_name='tt-manager',
        token='manager-tok',
        bus_socket='/run/channelmaster/tt-manager.sock',
    )
    assert 'TT_TOKEN_TT_DEVELOPER' not in env
    assert 'TT_TOKEN_TT_MANAGER' not in env
    assert env['TOPTIC_TOKEN'] == 'manager-tok'


def test_spawn_dispatches_to_channels_for_channels_mode(monkeypatch):
    """SessionManager.spawn should route mode=channels agents to
    _spawn_claude_channels."""
    from channelmaster.session import SessionManager

    sm = SessionManager()
    called = {}

    def fake_channels(agent_name, workdir, token, timeout, bus_socket):
        called['channels'] = (agent_name, bus_socket)
        return {'proc': 'fake', 'pid': 1234, 'started_at': None}

    monkeypatch.setattr(sm, '_spawn_claude_channels', fake_channels)

    agent_config = {
        'runtime': 'claude-code',
        'mode': 'channels',
        'bus_socket': '/run/channelmaster/tt-manager.sock',
    }
    sm.spawn(
        agent_name='tt-manager',
        agent_config=agent_config,
        workdir='/tmp/workdir',
        prompt='ignored in channels mode',
        token='abc',
        timeout=3600,
    )
    assert called['channels'] == ('tt-manager', '/run/channelmaster/tt-manager.sock')


def test_channels_env_sets_per_agent_claude_config_dir(monkeypatch):
    """Each channels-mode agent needs its own CLAUDE_CONFIG_DIR so
    concurrent Claude Code TUIs don't fight over .credentials.json and
    session state in a shared ~/.claude."""
    from channelmaster.session import build_channels_env, claude_config_dir_for
    monkeypatch.setenv('HOME', '/home/claude')
    env_mgr = build_channels_env(agent_name='manager', token='t1', bus_socket='/s1')
    env_dev = build_channels_env(agent_name='developer', token='t2', bus_socket='/s2')
    assert env_mgr['CLAUDE_CONFIG_DIR'] == '/home/claude/.claude/agents/manager'
    assert env_dev['CLAUDE_CONFIG_DIR'] == '/home/claude/.claude/agents/developer'
    # Helper exposes the same path construction for deploy tooling.
    assert claude_config_dir_for('reviewer') == '/home/claude/.claude/agents/reviewer'


def test_claude_config_dir_respects_home_env(monkeypatch):
    from channelmaster.session import claude_config_dir_for
    monkeypatch.setenv('HOME', '/custom/home')
    assert claude_config_dir_for('foo') == '/custom/home/.claude/agents/foo'


def test_ambient_claude_config_dir_is_not_forwarded(monkeypatch):
    """An inherited CLAUDE_CONFIG_DIR from the channelmaster pod env must
    NOT override the per-agent value, or all agents would share it again."""
    from channelmaster.session import build_channels_env
    monkeypatch.setenv('HOME', '/home/claude')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', '/some/other/path')
    env = build_channels_env(agent_name='manager', token='t', bus_socket='/s')
    assert env['CLAUDE_CONFIG_DIR'] == '/home/claude/.claude/agents/manager'


def test_spawn_dispatches_to_print_for_print_mode(monkeypatch):
    from channelmaster.session import SessionManager
    sm = SessionManager()
    called = {}

    def fake_on_demand(agent_name, workdir, prompt, token, timeout):
        called['on_demand'] = agent_name

    monkeypatch.setattr(sm, '_spawn_claude_on_demand', fake_on_demand)

    agent_config = {'runtime': 'claude-code', 'mode': 'on_demand'}
    sm.spawn(
        agent_name='tt-backup',
        agent_config=agent_config,
        workdir='/tmp/workdir',
        prompt='do the thing',
        token='abc',
        timeout=3600,
    )
    assert called['on_demand'] == 'tt-backup'


# ── channels mode: the env reaches the tmux pane through a 0600 file ────────


def test_env_file_is_private_and_sourceable(tmp_path, monkeypatch):
    import os
    import subprocess
    from channelmaster.session import write_env_file
    monkeypatch.setattr('tempfile.tempdir', str(tmp_path))
    tricky = "tt_live_ab'c $HOME #x"
    path = write_env_file({'TOPTIC_TOKEN': tricky, 'TERM': 'xterm'})
    try:
        assert os.stat(path).st_mode & 0o777 == 0o600
        out = subprocess.run(['/bin/sh', '-c', '. "$0"; printf %s "$TOPTIC_TOKEN"', path],
                             capture_output=True, text=True, env={}).stdout
        assert out == tricky
        # tmux sets the pane's own TERM; the file must not override it.
        assert 'TERM=' not in open(path).read()
    finally:
        os.remove(path)


def test_channels_spawn_keeps_token_out_of_tmux_argv(monkeypatch, tmp_path):
    from channelmaster import session as session_mod
    monkeypatch.setattr('tempfile.tempdir', str(tmp_path))
    monkeypatch.setattr(session_mod, '_STARTUP_PROMPT_TIMEOUT', 0)
    calls = []

    class _Result:
        returncode = 0
        stdout = '123'
        stderr = ''

    def fake_run(args, **kw):
        calls.append(args)
        return _Result()

    monkeypatch.setattr(session_mod.subprocess, 'run', fake_run)
    sm = session_mod.SessionManager()
    sm._spawn_claude_channels('tt-dev', str(tmp_path), 'tt_live_secret', 0, '/run/cm/tt-dev.sock')

    new_session = next(c for c in calls if c[:2] == ['tmux', 'new-session'])
    assert '-e' not in new_session
    assert not any('tt_live_secret' in arg for call in calls for arg in call)
    assert 'env -i' in new_session[-1]
    # The fake tmux never ran the launcher, so its env file is cleaned up.
    assert not list(tmp_path.glob(f'{session_mod._ENV_FILE_PREFIX}*'))


# ── the allowlist: Claude Code's own setup passes, TT and OpenBao settings don't ─


_CLAUDE_CODE_SETUP = {
    'CLAUDE_CODE_OAUTH_TOKEN': 'oauth', 'ANTHROPIC_BASE_URL': 'https://gateway.example',
    'CLAUDE_CODE_USE_BEDROCK': '1', 'AWS_REGION': 'eu-central-1', 'AWS_PROFILE': 'agents',
    'CLAUDE_CODE_USE_VERTEX': '1', 'CLOUD_ML_REGION': 'europe-west1',
    'GOOGLE_APPLICATION_CREDENTIALS': '/secrets/gcp.json',
    'HTTPS_PROXY': 'http://proxy:3128', 'NO_PROXY': 'localhost', 'NODE_EXTRA_CA_CERTS': '/ca.pem',
    'SHELL': '/bin/bash', 'TZ': 'Europe/Zurich',
}
_CHANNELMASTER_ONLY = {
    'TT_TOKEN_DEVELOPER': 'other-agent-token', 'TT_URL': 'https://toptic.example/api/v1',
    'OPENBAO_ADDR': 'http://openbao:8200', 'BAO_TOKEN': 'root', 'LOG_LEVEL': 'INFO',
}


def test_channels_env_forwards_claude_code_setup_and_nothing_tt(monkeypatch):
    from channelmaster.session import build_channels_env
    for key, value in {**_CLAUDE_CODE_SETUP, **_CHANNELMASTER_ONLY}.items():
        monkeypatch.setenv(key, value)

    env = build_channels_env(agent_name='tt-dev', token='own-token', bus_socket='/s')

    for key, value in _CLAUDE_CODE_SETUP.items():
        assert env[key] == value, key
    for key in _CHANNELMASTER_ONLY:
        assert key not in env, key
    assert env['TOPTIC_TOKEN'] == 'own-token'


def test_allowlist_holds_no_tt_or_openbao_names():
    from channelmaster.session import _SAFE_ENV_PASSTHROUGH
    for name in _SAFE_ENV_PASSTHROUGH:
        assert not name.startswith(('TT_', 'TOPTIC_', 'BAO_', 'OPENBAO_', 'CHANNELMASTER_')), name


def test_env_files_go_to_the_private_dir_and_leftovers_are_removed(tmp_path, monkeypatch):
    import os
    from channelmaster import session as session_mod
    private = tmp_path / 'run'
    private.mkdir(mode=0o755)
    leftover = private / f'{session_mod._ENV_FILE_PREFIX}abc123'
    leftover.write_text('TOPTIC_TOKEN=old\n')
    socket = private / 'tt-dev.sock'
    socket.write_text('')

    sm = session_mod.SessionManager(env_file_dir=str(private))

    assert os.stat(private).st_mode & 0o777 == 0o700
    assert not leftover.exists()
    assert socket.exists()  # only env files are cleaned up
    path = session_mod.write_env_file({'TOPTIC_TOKEN': 't'}, sm.env_file_dir)
    assert os.path.dirname(path) == str(private)
    os.remove(path)


def test_env_files_never_go_to_a_directory_that_could_be_someone_elses(tmp_path):
    """Task 224: SessionManager used a lenient check of its own that only warned; it now refuses like the bus."""
    import pytest
    from channelmaster import session as session_mod
    from channelmaster.channel_bus import UnsafeDirectoryError
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    link = tmp_path / 'run'
    link.symlink_to(elsewhere)

    with pytest.raises(UnsafeDirectoryError):
        session_mod.SessionManager(env_file_dir=str(link))


def test_channels_spawn_writes_its_env_file_into_the_private_dir(monkeypatch, tmp_path):
    from channelmaster import session as session_mod
    monkeypatch.setattr(session_mod, '_STARTUP_PROMPT_TIMEOUT', 0)
    private = tmp_path / 'run'
    seen = []

    class _Result:
        returncode = 0
        stdout = '123'
        stderr = ''

    def fake_run(args, **kw):
        if args[:2] == ['tmux', 'new-session']:
            seen.extend(p.name for p in private.iterdir())
        return _Result()

    monkeypatch.setattr(session_mod.subprocess, 'run', fake_run)
    sm = session_mod.SessionManager(env_file_dir=str(private))
    sm._spawn_claude_channels('tt-dev', str(tmp_path), 'tt_live_secret', 0, '/run/cm/tt-dev.sock')

    assert len(seen) == 1 and seen[0].startswith(session_mod._ENV_FILE_PREFIX)


# ── startup prompts: keys go only to the prompt that is on screen ───────────


def _fake_tmux_screens(monkeypatch, screens):
    """Fake subprocess.run: capture-pane returns `screens` in turn, keys are recorded."""
    from channelmaster import session as session_mod
    sent = []
    pending = list(screens)

    class _Result:
        returncode = 0
        stderr = ''

        def __init__(self, stdout=''):
            self.stdout = stdout

    def fake_run(args, **kw):
        if args[:2] == ['tmux', 'capture-pane']:
            return _Result(pending.pop(0) if pending else '')
        if args[:2] == ['tmux', 'send-keys']:
            sent.append(tuple(args[4:]))
        return _Result()

    monkeypatch.setattr(session_mod.subprocess, 'run', fake_run)
    monkeypatch.setattr(session_mod, '_PROMPT_POLL_INTERVAL', 0)
    return sent


def test_dev_channels_prompt_alone_gets_only_enter(monkeypatch):
    # bootstrap's skipDangerousModePermissionPrompt hides the bypass prompt:
    # a Down here would move the dev-channels focus to "Exit".
    from channelmaster import session as session_mod
    sent = _fake_tmux_screens(monkeypatch, [
        '', f'WARNING: {session_mod._DEV_CHANNELS_PROMPT_TITLE}\n 1. I am using this\n 2. Exit'])

    assert session_mod._confirm_startup_prompts('tt-dev', 'cm-tt-dev') is True
    assert sent == [session_mod._DEV_CHANNELS_PROMPT_KEYS]


def test_bypass_prompt_then_dev_channels_prompt(monkeypatch):
    from channelmaster import session as session_mod
    bypass = f'WARNING: {session_mod._BYPASS_PROMPT_TITLE}\n 1. No, exit\n 2. Yes, I accept'
    sent = _fake_tmux_screens(monkeypatch, [
        bypass, bypass, f'WARNING: {session_mod._DEV_CHANNELS_PROMPT_TITLE}'])

    assert session_mod._confirm_startup_prompts('tt-dev', 'cm-tt-dev') is True
    assert sent == [session_mod._BYPASS_PROMPT_KEYS, session_mod._DEV_CHANNELS_PROMPT_KEYS]


def test_no_keys_when_no_prompt_shows(monkeypatch):
    from channelmaster import session as session_mod
    sent = _fake_tmux_screens(monkeypatch, [])
    monkeypatch.setattr(session_mod, '_STARTUP_PROMPT_TIMEOUT', 0)

    assert session_mod._confirm_startup_prompts('tt-dev', 'cm-tt-dev') is False
    assert sent == []
