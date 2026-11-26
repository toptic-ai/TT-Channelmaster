"""Tests for the user-level token store.

Every test monkey-patches XDG_CONFIG_HOME to an ephemeral tmp_path so the
real ~/.config/ttcm/tokens.yaml on the developer's machine is untouched.
"""
import os
import stat
import subprocess
import sys

import pytest

from channelmaster import user_store
from channelmaster.user_store import UserStoreError


@pytest.fixture
def store_dir(tmp_path, monkeypatch):
    """Redirect the store to a per-test tmp dir."""
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    return tmp_path / 'ttcm' / 'tokens.yaml'


def test_load_missing_file_returns_empty_dict(store_dir):
    assert not store_dir.exists()
    assert user_store.load() == {}


def test_load_empty_file_returns_empty_dict(store_dir):
    store_dir.parent.mkdir(parents=True)
    store_dir.write_text('')
    assert user_store.load() == {}


def test_load_malformed_yaml_raises(store_dir):
    store_dir.parent.mkdir(parents=True)
    store_dir.write_text('not: valid: yaml:\n  nested wrong')
    with pytest.raises(UserStoreError) as excinfo:
        user_store.load()
    assert 'malformed YAML' in str(excinfo.value)


def test_load_non_mapping_top_level_raises(store_dir):
    store_dir.parent.mkdir(parents=True)
    store_dir.write_text('- just a list\n- of values\n')
    with pytest.raises(UserStoreError) as excinfo:
        user_store.load()
    assert 'top-level must be a mapping' in str(excinfo.value)


def test_load_non_mapping_profile_raises(store_dir):
    store_dir.parent.mkdir(parents=True)
    store_dir.write_text('myprofile: "not a dict"\n')
    with pytest.raises(UserStoreError) as excinfo:
        user_store.load()
    assert 'must be a mapping' in str(excinfo.value)


def test_save_creates_dir_with_0700(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_abc'})
    mode = stat.S_IMODE(os.stat(store_dir.parent).st_mode)
    assert mode == 0o700, f"dir mode is {oct(mode)}, expected 0o700"


def test_save_writes_file_with_0600(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_abc'})
    mode = stat.S_IMODE(os.stat(store_dir).st_mode)
    assert mode == 0o600, f"file mode is {oct(mode)}, expected 0o600"


def test_save_roundtrip(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_abc'})
    assert user_store.load() == {'personal': {'assistant': 'tt_live_abc'}}


def test_save_merges_without_wiping_other_profiles(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_a'})
    user_store.save('work', {'developer': 'tt_live_b'})
    data = user_store.load()
    assert data == {
        'personal': {'assistant': 'tt_live_a'},
        'work': {'developer': 'tt_live_b'},
    }


def test_save_updates_existing_role_in_same_profile(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_old'})
    user_store.save('personal', {'assistant': 'tt_live_new'})
    assert user_store.tokens_for('personal') == {'assistant': 'tt_live_new'}


def test_save_adds_role_alongside_existing(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_a'})
    user_store.save('personal', {'developer': 'tt_live_b'})
    assert user_store.tokens_for('personal') == {
        'assistant': 'tt_live_a',
        'developer': 'tt_live_b',
    }


def test_tokens_for_missing_profile_returns_empty(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_a'})
    assert user_store.tokens_for('nonexistent') == {}


def test_tokens_for_returns_copy_not_reference(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_a'})
    result = user_store.tokens_for('personal')
    result['assistant'] = 'mutated'
    assert user_store.tokens_for('personal')['assistant'] == 'tt_live_a'


def test_list_profiles_empty(store_dir):
    assert user_store.list_profiles() == {}


def test_list_profiles_returns_sorted_roles(store_dir):
    user_store.save('personal', {'z-role': 'tt_live_z', 'a-role': 'tt_live_a'})
    assert user_store.list_profiles() == {'personal': ['a-role', 'z-role']}


def test_delete_role_removes_entry(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_a', 'developer': 'tt_live_b'})
    assert user_store.delete_role('personal', 'assistant') is True
    assert user_store.tokens_for('personal') == {'developer': 'tt_live_b'}


def test_delete_role_missing_returns_false(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_a'})
    assert user_store.delete_role('personal', 'nonexistent') is False
    assert user_store.delete_role('nonexistent', 'assistant') is False
    assert user_store.tokens_for('personal') == {'assistant': 'tt_live_a'}


def test_delete_role_drops_empty_profile(store_dir):
    user_store.save('personal', {'assistant': 'tt_live_a'})
    user_store.delete_role('personal', 'assistant')
    assert 'personal' not in user_store.load()


def test_invalid_profile_name_rejected(store_dir):
    with pytest.raises(UserStoreError):
        user_store.save('has spaces', {'assistant': 'tt_live_a'})
    with pytest.raises(UserStoreError):
        user_store.tokens_for('has/slash')


def test_invalid_role_name_rejected(store_dir):
    with pytest.raises(UserStoreError):
        user_store.save('personal', {'role with space': 'tt_live_a'})
    with pytest.raises(UserStoreError):
        user_store.delete_role('personal', 'role/with/slash')


def test_valid_names_with_dots_dashes_underscores_accepted(store_dir):
    user_store.save('dev-team.v2', {'tt_manager_01': 'tt_live_a'})
    assert user_store.tokens_for('dev-team.v2') == {'tt_manager_01': 'tt_live_a'}


# ── CLI ──────────────────────────────────────────────────────────────────────


def _run_cli(*args, stdin=None, env=None):
    """Invoke the user_store CLI in a subprocess (real module exec path)."""
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, '-m', 'channelmaster.user_store', *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=full_env,
    )


def test_cli_list_empty(store_dir, monkeypatch):
    result = _run_cli('list', env={'XDG_CONFIG_HOME': str(store_dir.parent.parent)})
    assert result.returncode == 0
    assert 'No stored tokens.' in result.stdout


def test_cli_set_via_stdin_and_get_tokens(store_dir):
    xdg = str(store_dir.parent.parent)
    set_result = _run_cli('set', 'personal', 'assistant',
                          stdin='tt_live_abc\n',
                          env={'XDG_CONFIG_HOME': xdg})
    assert set_result.returncode == 0, set_result.stderr

    get_result = _run_cli('get-tokens', 'personal',
                          env={'XDG_CONFIG_HOME': xdg})
    assert get_result.returncode == 0
    assert get_result.stdout.strip() == 'assistant=tt_live_abc'


def test_cli_save_tokens_reads_stdin(store_dir):
    xdg = str(store_dir.parent.parent)
    result = _run_cli('save-tokens', 'devteam',
                      stdin='manager=tt_live_m\ndeveloper=tt_live_d\n',
                      env={'XDG_CONFIG_HOME': xdg})
    assert result.returncode == 0, result.stderr

    get_result = _run_cli('get-tokens', 'devteam', env={'XDG_CONFIG_HOME': xdg})
    lines = sorted(get_result.stdout.strip().splitlines())
    assert lines == ['developer=tt_live_d', 'manager=tt_live_m']


def test_cli_get_tokens_missing_profile_is_silent(store_dir):
    xdg = str(store_dir.parent.parent)
    result = _run_cli('get-tokens', 'nonexistent', env={'XDG_CONFIG_HOME': xdg})
    assert result.returncode == 0
    assert result.stdout == ''


def test_cli_unset_removes_entry(store_dir):
    xdg = str(store_dir.parent.parent)
    _run_cli('save-tokens', 'personal',
             stdin='assistant=tt_live_a\n',
             env={'XDG_CONFIG_HOME': xdg})
    unset_result = _run_cli('unset', 'personal', 'assistant',
                            env={'XDG_CONFIG_HOME': xdg})
    assert unset_result.returncode == 0

    get_result = _run_cli('get-tokens', 'personal', env={'XDG_CONFIG_HOME': xdg})
    assert get_result.stdout == ''


def test_cli_unset_missing_returns_1(store_dir):
    xdg = str(store_dir.parent.parent)
    result = _run_cli('unset', 'nonexistent', 'role', env={'XDG_CONFIG_HOME': xdg})
    assert result.returncode == 1
    assert 'No such entry' in result.stderr


def test_cli_malformed_store_reports_cleanly(store_dir):
    store_dir.parent.mkdir(parents=True)
    store_dir.write_text('[not, a, mapping]\n')
    xdg = str(store_dir.parent.parent)
    result = _run_cli('list', env={'XDG_CONFIG_HOME': xdg})
    assert result.returncode == 2
    assert 'top-level must be a mapping' in result.stderr
