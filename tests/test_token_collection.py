"""Integration tests for deploy/common.sh's token-collection flow.

Drive the bash functions via subprocess with a controlled XDG_CONFIG_HOME,
so the user's real ~/.config/ttcm/tokens.yaml is never touched.

The test harness sources deploy/common.sh in a subshell, sets the minimum
globals the functions read, and asserts on printed output + side effects
(written files via the user_store module).
"""
import os
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_SH = REPO_ROOT / 'deploy' / 'common.sh'


def _run_bash(script: str, *, xdg_home: Path, cwd: Path = None,
              stdin: str = '', extra_env: dict | None = None) -> subprocess.CompletedProcess:
    """Run a bash snippet that has already sourced common.sh.

    Disables the interactive `step`/`ok`/`info` colour output by setting a
    non-tty; otherwise the assertions become brittle to terminal width.
    """
    env = os.environ.copy()
    env['XDG_CONFIG_HOME'] = str(xdg_home)
    env['PYTHONPATH'] = str(REPO_ROOT)
    if extra_env:
        env.update(extra_env)
    full = f"source '{COMMON_SH}'\n{script}\n"
    return subprocess.run(
        ['bash', '-c', full],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd or REPO_ROOT),
    )


@pytest.fixture
def xdg_home(tmp_path):
    return tmp_path / 'xdg'


@pytest.fixture
def config_fixture(tmp_path):
    """A minimal config dir so parse_config-dependent helpers have state."""
    cfg_dir = tmp_path / 'my-project'
    cfg_dir.mkdir()
    (cfg_dir / 'channelmaster.yaml').write_text(textwrap.dedent("""
        tt:
          url: http://localhost:8888/api/v1
        auth:
          mode: env
        roles:
          assistant:
            runtime: claude-code
            role: "An assistant."
    """))
    return cfg_dir


# ── resolve_profile ──────────────────────────────────────────────────────────


def test_resolve_profile_from_env_var(xdg_home, config_fixture):
    script = f"""
        CONFIG_DIR='{config_fixture}'
        CONFIG_FILE='{config_fixture}/channelmaster.yaml'
        TTCM_PROFILE=my-override
        resolve_profile
        echo "PROFILE=${{PROFILE}}"
    """
    result = _run_bash(script, xdg_home=xdg_home)
    assert result.returncode == 0, result.stderr
    assert 'PROFILE=my-override' in result.stdout


def test_resolve_profile_from_yaml_field(xdg_home, tmp_path):
    cfg = tmp_path / 'generic-name'
    cfg.mkdir()
    (cfg / 'channelmaster.yaml').write_text(textwrap.dedent("""
        tt:
          url: http://localhost
        auth: {mode: env}
        profile: from-yaml
        roles:
          a:
            role: "x"
    """))
    script = f"""
        CONFIG_DIR='{cfg}'
        CONFIG_FILE='{cfg}/channelmaster.yaml'
        unset TTCM_PROFILE
        unset PROFILE
        resolve_profile
        echo "PROFILE=${{PROFILE}}"
    """
    result = _run_bash(script, xdg_home=xdg_home)
    assert result.returncode == 0, result.stderr
    assert 'PROFILE=from-yaml' in result.stdout


def test_resolve_profile_defaults_to_config_basename(xdg_home, config_fixture):
    script = f"""
        CONFIG_DIR='{config_fixture}'
        CONFIG_FILE='{config_fixture}/channelmaster.yaml'
        unset TTCM_PROFILE
        unset PROFILE
        resolve_profile
        echo "PROFILE=${{PROFILE}}"
    """
    result = _run_bash(script, xdg_home=xdg_home)
    assert result.returncode == 0, result.stderr
    assert 'PROFILE=my-project' in result.stdout


# ── load_stored_tokens ───────────────────────────────────────────────────────


def test_load_stored_tokens_reads_yaml_file(xdg_home):
    store = xdg_home / 'ttcm' / 'tokens.yaml'
    store.parent.mkdir(parents=True)
    store.write_text(yaml.safe_dump({
        'team-a': {'manager': 'tt_live_m', 'developer': 'tt_live_d'},
    }))
    script = """
        PROFILE=team-a
        load_stored_tokens
        for k in "${!STORED_TOKENS[@]}"; do
            echo "$k=${STORED_TOKENS[$k]}"
        done | sort
    """
    result = _run_bash(script, xdg_home=xdg_home)
    assert result.returncode == 0, result.stderr
    lines = sorted(l for l in result.stdout.strip().splitlines() if '=' in l)
    assert lines == ['developer=tt_live_d', 'manager=tt_live_m']


def test_load_stored_tokens_missing_profile_gives_empty(xdg_home):
    # Empty dir — no file at all.
    script = """
        PROFILE=nonexistent
        load_stored_tokens
        echo "COUNT=${#STORED_TOKENS[@]}"
    """
    result = _run_bash(script, xdg_home=xdg_home)
    assert result.returncode == 0, result.stderr
    assert 'COUNT=0' in result.stdout


# ── _resolve_single_token ────────────────────────────────────────────────────


def test_resolve_single_token_prefers_env(xdg_home):
    store = xdg_home / 'ttcm' / 'tokens.yaml'
    store.parent.mkdir(parents=True)
    store.write_text(yaml.safe_dump({'p': {'assistant': 'tt_live_store'}}))
    script = """
        PROFILE=p
        load_stored_tokens
        _resolve_single_token assistant
        echo "TOK=${TOKENS[assistant]} SRC=${TOKEN_SOURCE[assistant]}"
    """
    result = _run_bash(
        script, xdg_home=xdg_home,
        extra_env={'TT_TOKEN_ASSISTANT': 'tt_live_env'}
    )
    assert result.returncode == 0, result.stderr
    assert 'TOK=tt_live_env SRC=env' in result.stdout


def test_resolve_single_token_falls_back_to_store(xdg_home):
    store = xdg_home / 'ttcm' / 'tokens.yaml'
    store.parent.mkdir(parents=True)
    store.write_text(yaml.safe_dump({'p': {'assistant': 'tt_live_store'}}))
    script = """
        unset TT_TOKEN_ASSISTANT
        PROFILE=p
        load_stored_tokens
        _resolve_single_token assistant
        echo "TOK=${TOKENS[assistant]} SRC=${TOKEN_SOURCE[assistant]}"
    """
    result = _run_bash(script, xdg_home=xdg_home)
    assert result.returncode == 0, result.stderr
    assert 'TOK=tt_live_store SRC=store' in result.stdout


# ── offer_save_prompted_tokens ───────────────────────────────────────────────


def test_offer_save_prompted_writes_on_yes(xdg_home):
    script = """
        PROFILE=newprofile
        PROMPTED_ROLES=(assistant)
        TOKENS[assistant]=tt_live_freshly_pasted
        TOKEN_SOURCE[assistant]=prompt
        offer_save_prompted_tokens
    """
    # stdin feeds 'y' to the "save?" prompt
    result = _run_bash(script, xdg_home=xdg_home, stdin='y\n')
    assert result.returncode == 0, result.stderr

    stored = xdg_home / 'ttcm' / 'tokens.yaml'
    assert stored.exists()
    data = yaml.safe_load(stored.read_text())
    assert data == {'newprofile': {'assistant': 'tt_live_freshly_pasted'}}


def test_offer_save_prompted_skips_on_no(xdg_home):
    script = """
        PROFILE=newprofile
        PROMPTED_ROLES=(assistant)
        TOKENS[assistant]=tt_live_freshly_pasted
        TOKEN_SOURCE[assistant]=prompt
        offer_save_prompted_tokens
    """
    result = _run_bash(script, xdg_home=xdg_home, stdin='n\n')
    assert result.returncode == 0, result.stderr
    assert not (xdg_home / 'ttcm' / 'tokens.yaml').exists()


def test_offer_save_prompted_nothing_to_save_is_silent(xdg_home):
    script = """
        PROFILE=p
        PROMPTED_ROLES=()
        offer_save_prompted_tokens
        echo "DONE"
    """
    result = _run_bash(script, xdg_home=xdg_home)
    assert result.returncode == 0, result.stderr
    assert 'DONE' in result.stdout
    assert not (xdg_home / 'ttcm' / 'tokens.yaml').exists()


def test_offer_save_prompted_auto_refreshes_stale_store_tokens(xdg_home):
    # Seed an existing store entry (it's the "stale" one that got refreshed).
    store = xdg_home / 'ttcm' / 'tokens.yaml'
    store.parent.mkdir(parents=True)
    store.write_text(yaml.safe_dump({'p': {'assistant': 'tt_live_stale'}}))

    script = """
        PROFILE=p
        PROMPTED_ROLES=()
        TOKENS[assistant]=tt_live_refreshed
        TOKEN_SOURCE[assistant]=store-refresh
        offer_save_prompted_tokens
    """
    # No stdin — store-refresh doesn't ask.
    result = _run_bash(script, xdg_home=xdg_home)
    assert result.returncode == 0, result.stderr

    data = yaml.safe_load(store.read_text())
    assert data == {'p': {'assistant': 'tt_live_refreshed'}}
