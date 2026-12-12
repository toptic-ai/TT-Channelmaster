"""Tests for config loading and URL derivation.

ws_url derivation must strip the REST API path. load_config raises
ConfigError instead of sys.exit.
"""

import os
import tempfile
import textwrap

import pytest

from channelmaster.config import ConfigError, load_config, derive_ws_url, resolve_mcp_server_args


def _write_config(tmpdir, body):
    path = os.path.join(tmpdir, 'channelmaster.yaml')
    with open(path, 'w') as f:
        f.write(textwrap.dedent(body))
    return path


def test_derive_ws_url_strips_api_path():
    # ws_url derivation must not inherit the /api/v1 REST prefix.
    assert derive_ws_url('http://localhost:8888/api/v1') == 'ws://localhost:8888'
    assert derive_ws_url('https://toptic.ai/api/v1') == 'wss://toptic.ai'


def test_derive_ws_url_no_api_path():
    # Plain host without REST prefix still works.
    assert derive_ws_url('http://localhost:8888') == 'ws://localhost:8888'
    assert derive_ws_url('https://toptic.ai') == 'wss://toptic.ai'


def test_derive_ws_url_trailing_slash():
    assert derive_ws_url('http://localhost:8888/api/v1/') == 'ws://localhost:8888'


def test_load_config_derives_ws_url_without_explicit_setting(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            role: "test role"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert cfg['tt']['ws_url'] == 'ws://localhost:8888'


def test_load_config_respects_explicit_ws_url(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
          ws_url: ws://other-host:9999
        roles:
          tt-manager:
            tt_username: tt-manager
            role: "test role"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert cfg['tt']['ws_url'] == 'ws://other-host:9999'


def test_load_config_missing_raises(tmp_path):
    # Missing config should raise ConfigError, not call sys.exit.
    missing = os.path.join(str(tmp_path), 'nope.yaml')
    with pytest.raises(ConfigError):
        load_config(missing)


def test_load_config_missing_tt_url_raises(tmp_path):
    path = _write_config(str(tmp_path), """
        roles:
          tt-manager:
            tt_username: tt-manager
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError):
        load_config(path)



def test_load_config_rejects_unknown_runtime(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: bogus
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError):
        load_config(path)


def test_load_config_accepts_channels_mode(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            mode: channels
            role: "test role"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert cfg['roles']['tt-manager']['mode'] == 'channels'


def test_load_config_defaults_to_channels_mode(tmp_path):
    """Agents without explicit mode should default to channels."""
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            role: "test role"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    # The loader doesn't have to populate the default explicitly —
    # downstream code uses agent_config.get('mode', 'channels').
    # Just verify the config loads without error.
    assert cfg['roles']['tt-manager'].get('mode', 'channels') == 'channels'


def test_load_config_rejects_unknown_claude_mode(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            mode: bogus
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError, match='mode'):
        load_config(path)


def test_load_config_accepts_valid_restart_at(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            restart_at: "03:00"
            role: "test role"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert cfg['roles']['tt-manager']['restart_at'] == '03:00'


def test_load_config_rejects_invalid_restart_at(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            restart_at: "25:99"
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError, match='restart_at'):
        load_config(path)


def test_load_config_accepts_missing_restart_at(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            role: "test role"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert 'restart_at' not in cfg['roles']['tt-manager']


def test_load_config_accepts_bus_socket_dir(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        bus:
          socket_dir: /run/channelmaster
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            role: "test role"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert cfg['bus']['socket_dir'] == '/run/channelmaster'


def test_load_config_accepts_agent_context(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            role: "test role"
            context:
              local_env_url: "http://localhost:8888"
              test_user_username: "tester"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    ctx = cfg['roles']['tt-manager']['context']
    assert ctx['local_env_url'] == 'http://localhost:8888'


def test_load_config_rejects_non_dict_context(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            role: "test role"
            context: "this is not a dict"
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError, match='context'):
        load_config(path)


def test_load_config_accepts_test_command(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            tt_username: tt-manager
            runtime: claude-code
            role: "test role"
            test_command: "python manage.py test"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert cfg['roles']['tt-manager']['test_command'] == 'python manage.py test'


def test_load_config_loads_role_from_file(tmp_path):
    role_dir = tmp_path / "roles"
    role_dir.mkdir()
    (role_dir / "manager.md").write_text("You are the project manager.\nYou do NOT write code.")

    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          manager:
            tt_username: tt-manager
            runtime: claude-code
            role_file: roles/manager.md
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert "project manager" in cfg['roles']['manager']['role']
    assert "NOT write code" in cfg['roles']['manager']['role']


def test_load_config_role_file_not_found_raises(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          manager:
            tt_username: tt-manager
            runtime: claude-code
            role_file: roles/nonexistent.md
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError, match='role_file'):
        load_config(path)


def test_load_config_missing_role_raises(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          manager:
            tt_username: tt-manager
            runtime: claude-code
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError, match='role'):
        load_config(path)


def test_load_config_loads_include_files(tmp_path):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    (shared_dir / "coding-standards.md").write_text("## Coding standards\n\nSemantic functions...")

    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          developer:
            tt_username: tt-developer
            runtime: claude-code
            role: "A developer."
            include_files:
              - shared/coding-standards.md
        auth:
          mode: env
    """)
    cfg = load_config(path)
    included = cfg['roles']['developer'].get('_included_content', [])
    assert len(included) == 1
    assert 'Semantic functions' in included[0]


def test_load_config_accepts_roles_key(tmp_path):
    """'roles:' is the only supported top-level key for role definitions."""
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-manager:
            runtime: claude-code
            role: "test role"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert cfg['roles']['tt-manager']['role'] == 'test role'


def test_load_config_include_file_not_found_raises(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          developer:
            tt_username: tt-developer
            runtime: claude-code
            role: "A developer."
            include_files:
              - shared/nonexistent.md
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError, match='include_file'):
        load_config(path)


# ── profile (top-level) ──────────────────────────────────────────────────────


def _base_config_body(extra='', role_extra=''):
    return f"""
        tt:
          url: http://localhost:8888/api/v1
        auth:
          mode: env
        roles:
          dev:
            runtime: claude-code
            role: "A dev."
            {role_extra}
        {extra}
    """


def test_profile_accepts_valid_name(tmp_path):
    path = _write_config(str(tmp_path), _base_config_body(extra='profile: my-team-v2'))
    cfg = load_config(path)
    assert cfg['profile'] == 'my-team-v2'


def test_profile_missing_is_accepted(tmp_path):
    path = _write_config(str(tmp_path), _base_config_body())
    cfg = load_config(path)
    assert cfg.get('profile') is None


def test_profile_rejects_spaces(tmp_path):
    path = _write_config(str(tmp_path), _base_config_body(extra='profile: "has space"'))
    with pytest.raises(ConfigError, match='profile'):
        load_config(path)


def test_profile_rejects_slash(tmp_path):
    path = _write_config(str(tmp_path), _base_config_body(extra='profile: "a/b"'))
    with pytest.raises(ConfigError, match='profile'):
        load_config(path)


def test_profile_rejects_non_string(tmp_path):
    path = _write_config(str(tmp_path), _base_config_body(extra='profile: 42'))
    with pytest.raises(ConfigError, match='profile must be a string'):
        load_config(path)


def test_profile_rejects_uppercase(tmp_path):
    # Docker compose project names must be lowercase; enforce at config load.
    path = _write_config(str(tmp_path), _base_config_body(extra='profile: MyTeam'))
    with pytest.raises(ConfigError, match='lowercase'):
        load_config(path)


def test_profile_rejects_dot(tmp_path):
    # k8s DNS-1123 subdomain components allow dots only in FQDN contexts,
    # not in resource name prefixes.
    path = _write_config(str(tmp_path), _base_config_body(extra='profile: team.v2'))
    with pytest.raises(ConfigError, match='hyphens only'):
        load_config(path)


def test_profile_rejects_underscore(tmp_path):
    # k8s resource names don't allow underscores.
    path = _write_config(str(tmp_path), _base_config_body(extra='profile: my_team'))
    with pytest.raises(ConfigError, match='hyphens only'):
        load_config(path)


def test_profile_rejects_leading_hyphen(tmp_path):
    # Must start with alnum (k8s DNS-1123 rule).
    path = _write_config(str(tmp_path), _base_config_body(extra='profile: "-team"'))
    with pytest.raises(ConfigError, match='must start with alnum'):
        load_config(path)


# ── auth defaults ────────────────────────────────────────────────────────────


def test_config_without_auth_block_parses(tmp_path):
    """User configs should not need to specify auth — infrastructure
    concern handled by deploy tooling. Missing auth → empty dict; TokenManager
    resolves mode=env at runtime via its own default."""
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          dev:
            runtime: claude-code
            role: "A dev."
    """)
    cfg = load_config(path)
    assert cfg.get('auth') == {}

    from channelmaster.auth import TokenManager
    tm = TokenManager(cfg['auth'])
    assert tm.mode == 'env'


def test_config_with_explicit_auth_mode_passes_through(tmp_path, monkeypatch):
    """When auth.openbao.addr is set in YAML and no OPENBAO_ADDR env var is
    present, the YAML value passes through unchanged.

    Strips OPENBAO_ADDR from the env first — without that, the ambient
    cluster-local value on the agent pod silently overrides the test fixture
    (the documented env-takes-precedence behavior, but not what this test is
    checking)."""
    monkeypatch.delenv('OPENBAO_ADDR', raising=False)
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        auth:
          mode: openbao
          openbao:
            addr: http://openbao.ns.svc:8200
        roles:
          dev:
            runtime: claude-code
            role: "A dev."
    """)
    cfg = load_config(path)
    assert cfg['auth']['mode'] == 'openbao'
    assert cfg['auth']['openbao']['addr'] == 'http://openbao.ns.svc:8200'


def test_openbao_addr_env_overrides_yaml(tmp_path, monkeypatch):
    """Documented behavior (load_config docstring): OPENBAO_ADDR env var
    takes precedence over the YAML value. Pins the env-wins direction so a
    future "config is authoritative" refactor would surface as a test break,
    and so the override stays an intentional behavior rather than an
    accidental one."""
    monkeypatch.setenv('OPENBAO_ADDR', 'http://openbao.from-env:8200')
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        auth:
          mode: openbao
          openbao:
            addr: http://openbao.from-yaml:8200
        roles:
          dev:
            runtime: claude-code
            role: "A dev."
    """)
    cfg = load_config(path)
    assert cfg['auth']['openbao']['addr'] == 'http://openbao.from-env:8200'


# ── project_dir (per-role) ───────────────────────────────────────────────────


def test_project_dir_absolute_path_accepted(tmp_path):
    path = _write_config(str(tmp_path),
                         _base_config_body(role_extra='project_dir: /home/me/myproject'))
    cfg = load_config(path)
    assert cfg['roles']['dev']['project_dir'] == '/home/me/myproject'


def test_project_dir_missing_is_accepted(tmp_path):
    path = _write_config(str(tmp_path), _base_config_body())
    cfg = load_config(path)
    assert 'project_dir' not in cfg['roles']['dev']


def test_project_dir_relative_path_rejected(tmp_path):
    path = _write_config(str(tmp_path),
                         _base_config_body(role_extra='project_dir: ./myproject'))
    with pytest.raises(ConfigError, match='absolute path'):
        load_config(path)


def test_project_dir_non_string_rejected(tmp_path):
    path = _write_config(str(tmp_path),
                         _base_config_body(role_extra='project_dir: 42'))
    with pytest.raises(ConfigError, match='project_dir must be a string'):
        load_config(path)


def test_project_dir_rejects_special_chars(tmp_path):
    # Backticks break the markdown span in CLAUDE.md; $ and " are shell
    # injection vectors for any downstream tooling.
    for bad in ['/tmp/has`backtick', '/tmp/has"quote', '/tmp/has$dollar']:
        path = _write_config(
            str(tmp_path),
            _base_config_body(role_extra=f'project_dir: {bad!r}')
        )
        with pytest.raises(ConfigError, match='forbidden characters'):
            load_config(path)


# ── heartbeat schema ─────────────────────────────────────────────────────────


def _config_with_heartbeat(tmp_path, heartbeat_yaml, prompt_files=None):
    prompts_dir = tmp_path / 'prompts'
    prompts_dir.mkdir(exist_ok=True)
    for name in (prompt_files or ['p.md']):
        (prompts_dir / name).write_text('test prompt')
    body = f"""
        tt:
          url: http://localhost:8888/api/v1
        roles:
          dev:
            tt_username: tt-dev
            runtime: claude-code
            role: "test"
            heartbeat:
              {heartbeat_yaml}
        auth:
          mode: env
    """
    return _write_config(str(tmp_path), body)


def test_heartbeat_legacy_cron_string_still_accepted(tmp_path):
    # report-bot / security-bot configs use the bare cron form. Don't break them.
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          dev:
            tt_username: tt-dev
            runtime: claude-code
            role: "test"
            heartbeat: "0 8 * * 1"
        auth:
          mode: env
    """)
    cfg = load_config(path)
    assert cfg['roles']['dev']['heartbeat'] == "0 8 * * 1"


def test_heartbeat_dict_form_normalized_to_list(tmp_path):
    path = _config_with_heartbeat(tmp_path,
        'cadence: 2h\n              prompt_file: prompts/p.md')
    cfg = load_config(path)
    entries = cfg['roles']['dev']['heartbeat']
    assert isinstance(entries, list)
    assert len(entries) == 1
    assert entries[0]['cadence'] == '2h'
    assert entries[0]['prompt_file'] == 'prompts/p.md'


def test_heartbeat_list_form_accepted(tmp_path):
    path = _config_with_heartbeat(tmp_path,
        """- cadence: 2h
                prompt_file: prompts/p.md
              - cadence: 1d
                prompt_file: prompts/q.md""",
        prompt_files=['p.md', 'q.md'])
    cfg = load_config(path)
    entries = cfg['roles']['dev']['heartbeat']
    assert len(entries) == 2


def test_heartbeat_full_shape_accepted(tmp_path):
    path = _config_with_heartbeat(tmp_path,
        """- cadence: 30m
                prompt_file: prompts/p.md
                hours: "08-20"
                timezone: Europe/Zurich""")
    cfg = load_config(path)
    entry = cfg['roles']['dev']['heartbeat'][0]
    assert entry['hours'] == '08-20'
    assert entry['timezone'] == 'Europe/Zurich'


def test_heartbeat_rejects_missing_cadence(tmp_path):
    path = _config_with_heartbeat(tmp_path,
        'prompt_file: prompts/p.md')
    with pytest.raises(ConfigError, match='cadence'):
        load_config(path)


def test_heartbeat_rejects_missing_prompt_file(tmp_path):
    path = _config_with_heartbeat(tmp_path,
        'cadence: 2h')
    with pytest.raises(ConfigError, match='prompt_file'):
        load_config(path)


def test_heartbeat_rejects_prompt_file_not_on_disk(tmp_path):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          dev:
            tt_username: tt-dev
            runtime: claude-code
            role: "test"
            heartbeat:
              cadence: 2h
              prompt_file: prompts/missing.md
        auth:
          mode: env
    """)
    with pytest.raises(ConfigError, match='not found'):
        load_config(path)


def test_heartbeat_skips_disk_check_when_prompt_content_baked(tmp_path):
    # k8s deploy inlines the prompt content into the yaml at deploy time
    # (same pattern as role_file). At runtime inside the container the
    # prompts/ dir doesn't exist, so config.py must trust the baked content
    # and not require the file on disk.
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        roles:
          dev:
            tt_username: tt-dev
            runtime: claude-code
            role: "test"
            heartbeat:
              cadence: 2h
              prompt_file: prompts/missing.md
              _prompt_content: "Sweep the board."
        auth:
          mode: env
    """)
    cfg = load_config(path)
    entry = cfg['roles']['dev']['heartbeat'][0]
    assert entry['_prompt_content'] == "Sweep the board."


def test_heartbeat_rejects_bad_cadence_syntax(tmp_path):
    path = _config_with_heartbeat(tmp_path,
        '''cadence: "2 hours"
              prompt_file: prompts/p.md''')
    with pytest.raises(ConfigError, match='cadence'):
        load_config(path)


def test_heartbeat_rejects_bad_hours_syntax(tmp_path):
    path = _config_with_heartbeat(tmp_path,
        '''cadence: 2h
              prompt_file: prompts/p.md
              hours: "08:00-20:00"''')
    with pytest.raises(ConfigError, match='hours'):
        load_config(path)


def test_heartbeat_rejects_unknown_timezone(tmp_path):
    path = _config_with_heartbeat(tmp_path,
        '''cadence: 2h
              prompt_file: prompts/p.md
              timezone: Mars/Olympus''')
    with pytest.raises(ConfigError, match='IANA'):
        load_config(path)


def test_project_dir_with_repos_logs_warning(tmp_path, caplog):
    path = _write_config(str(tmp_path), """
        tt:
          url: http://localhost:8888/api/v1
        auth:
          mode: env
        roles:
          dev:
            runtime: claude-code
            role: "A dev."
            project_dir: /home/me/myproject
            repos:
              - url: git@example.com:foo/bar.git
                path: bar
    """)
    import logging
    with caplog.at_level(logging.WARNING, logger='channelmaster.config'):
        cfg = load_config(path)
    assert cfg['roles']['dev']['project_dir'] == '/home/me/myproject'
    assert any('project_dir' in r.message and 'repos' in r.message
               for r in caplog.records)


# ── repo paths must keep the synced documents/ directory out of a repo ──────


def _config_with_repo_path(tmp_path, repo_path):
    return _write_config(str(tmp_path), f"""
        tt:
          url: http://localhost:8888/api/v1
        roles:
          tt-dev:
            tt_username: tt-dev
            role: "test role"
            repos:
              - url: git@example.com:org/repo.git
                path: {repo_path!r}
        auth:
          mode: env
    """)


@pytest.mark.parametrize('repo_path', ['.', './', 'documents', 'documents/repo', './documents/x'])
def test_repo_path_holding_the_documents_dir_is_refused(tmp_path, repo_path):
    with pytest.raises(ConfigError, match='documents'):
        load_config(_config_with_repo_path(tmp_path, repo_path))


@pytest.mark.parametrize('repo_path', ['myrepo', 'org/repo', 'documentation'])
def test_repo_path_beside_the_documents_dir_is_accepted(tmp_path, repo_path):
    load_config(_config_with_repo_path(tmp_path, repo_path))


# ── runtimes ─────────────────────────────────────────────────────────────────


def _config_with_runtime(tmp_path, role_fields):
    import yaml
    role = {'tt_username': 'bot', **role_fields}
    body = yaml.safe_dump({'tt': {'url': 'http://localhost:8888/api/v1'},
                           'roles': {'bot': role}, 'auth': {'mode': 'env'}})
    return _write_config(str(tmp_path), body)


def test_openai_runtime_is_refused(tmp_path):
    """No session code runs it; accepting it would deploy a role that never starts."""
    with pytest.raises(ConfigError, match='unknown runtime'):
        load_config(_config_with_runtime(tmp_path, {'runtime': 'openai'}))


def test_python_runtime_needs_a_command(tmp_path):
    with pytest.raises(ConfigError, match='command'):
        load_config(_config_with_runtime(tmp_path, {'runtime': 'python'}))


@pytest.mark.parametrize('command', ['python3 job.py', ['python3', 'job.py']])
def test_python_runtime_with_command_is_accepted(tmp_path, command):
    cfg = load_config(_config_with_runtime(tmp_path, {'runtime': 'python', 'command': command}))
    assert cfg['roles']['bot']['runtime'] == 'python'


def test_repo_named_documents_without_path_is_refused(tmp_path):
    """Without `path` the clone takes the repo's name, so a repo called
    `documents` would land on the synced documents directory too."""
    import yaml
    body = yaml.safe_dump({'tt': {'url': 'http://localhost:8888/api/v1'}, 'auth': {'mode': 'env'},
                           'roles': {'tt-dev': {'tt_username': 'tt-dev', 'role': 'test role',
                                                'repos': [{'url': 'git@example.com:org/documents.git'}]}}})
    with pytest.raises(ConfigError, match='documents'):
        load_config(_write_config(str(tmp_path), body))


# ── MCP server script paths resolve against the config folder ───────────────


def test_relative_mcp_script_becomes_absolute(tmp_path):
    (tmp_path / 'mcp').mkdir()
    (tmp_path / 'mcp' / 'deploy.py').write_text('')
    spec = {'command': 'python3', 'args': ['mcp/deploy.py', '--read-only']}
    assert resolve_mcp_server_args(spec, str(tmp_path))['args'] == [
        str(tmp_path / 'mcp' / 'deploy.py'), '--read-only']


def test_absolute_and_non_path_args_are_unchanged(tmp_path):
    spec = {'command': 'node', 'args': ['/opt/mcp/github/index.js', 'serve']}
    assert resolve_mcp_server_args(spec, str(tmp_path)) == spec


def test_spec_without_args_is_unchanged(tmp_path):
    assert resolve_mcp_server_args({'command': 'x'}, str(tmp_path)) == {'command': 'x'}


def test_mcp_arg_outside_the_config_folder_is_unchanged(tmp_path, caplog):
    """Only what the config folder holds is shipped to the k3s pod, so a
    `../` path is left as written. The deploy stops on it; a run without a
    deploy (bare metal) gets a warning naming it."""
    import logging
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    (tmp_path / 'outside.py').write_text('')
    spec = {'command': 'python3', 'args': ['../outside.py']}
    with caplog.at_level(logging.WARNING, logger='channelmaster.config'):
        assert resolve_mcp_server_args(spec, str(config_dir)) == spec
    assert any('../outside.py' in r.getMessage() and 'leaves the config folder' in r.getMessage()
               for r in caplog.records)


def test_missing_mcp_script_under_the_mcp_folder_is_unchanged_with_a_warning(tmp_path, caplog):
    import logging
    (tmp_path / 'mcp').mkdir()
    spec = {'command': 'python3', 'args': ['mcp/deplyo.py']}
    with caplog.at_level(logging.WARNING, logger='channelmaster.config'):
        assert resolve_mcp_server_args(spec, str(tmp_path)) == spec
    assert any('mcp/deplyo.py' in r.getMessage() and 'not found' in r.getMessage() for r in caplog.records)


def test_resolving_mcp_args_leaves_the_given_spec_alone(tmp_path):
    (tmp_path / 'deploy.py').write_text('')
    args = ['deploy.py']
    spec = {'command': 'python3', 'args': args}
    resolve_mcp_server_args(spec, str(tmp_path))
    assert spec == {'command': 'python3', 'args': ['deploy.py']}
    assert spec['args'] is args


def test_load_config_resolves_mcp_args(tmp_path):
    import yaml
    (tmp_path / 'mcp').mkdir()
    (tmp_path / 'mcp' / 'deploy.py').write_text('')
    body = yaml.safe_dump({'tt': {'url': 'http://localhost:8888/api/v1'}, 'auth': {'mode': 'env'},
                           'roles': {'a': {'role': 'test role',
                                           'mcp_servers': {'deploy': {'command': 'python3',
                                                                      'args': ['mcp/deploy.py']}}}}})
    config = load_config(_write_config(str(tmp_path), body))
    assert config['roles']['a']['mcp_servers']['deploy']['args'][0] == str(tmp_path / 'mcp' / 'deploy.py')
