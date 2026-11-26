"""Tests for channelmaster.bao_client.

All cluster interactions go through subprocess.run — mocking that lets
us assert exact kubectl invocations without a live cluster.
"""
from __future__ import annotations

import json
import subprocess
from unittest.mock import patch, MagicMock

import pytest
import yaml

from channelmaster import bao_client, user_store


def _run_result(stdout: str = '', stderr: str = '', returncode: int = 0):
    r = MagicMock()
    r.stdout = stdout
    r.stderr = stderr
    r.returncode = returncode
    return r


# ── find_bao_service ────────────────────────────────────────────────────────


def test_find_bao_service_returns_first_openbao_service():
    svc_payload = {
        'items': [
            {'metadata': {'name': 'kubernetes', 'namespace': 'default'},
             'spec': {'ports': [{'port': 443, 'protocol': 'TCP'}]}},
            {'metadata': {'name': 'openbao', 'namespace': 'toptic'},
             'spec': {'ports': [{'port': 8200, 'protocol': 'TCP'}]}},
        ],
    }
    calls: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ['kubectl', 'get', 'svc']:
            return _run_result(stdout=json.dumps(svc_payload))
        if 'exec' in cmd:
            return _run_result(stdout='/usr/local/bin/bao\n')
        return _run_result(returncode=1)

    with patch('channelmaster.bao_client.subprocess.run', side_effect=fake_run):
        svc = bao_client.find_bao_service()

    assert svc is not None
    assert svc.namespace == 'toptic'
    assert svc.port == 8200
    assert svc.binary == 'bao'
    assert svc.address == 'http://127.0.0.1:8200'


def test_find_bao_service_returns_none_when_no_openbao_service():
    payload = {'items': [{'metadata': {'name': 'kubernetes', 'namespace': 'default'},
                          'spec': {'ports': [{'port': 443, 'protocol': 'TCP'}]}}]}
    with patch('channelmaster.bao_client.subprocess.run',
               return_value=_run_result(stdout=json.dumps(payload))):
        assert bao_client.find_bao_service() is None


def test_find_bao_service_returns_none_on_kubectl_failure():
    def boom(*a, **kw):
        raise subprocess.CalledProcessError(1, a[0])
    with patch('channelmaster.bao_client.subprocess.run', side_effect=boom):
        assert bao_client.find_bao_service() is None


def test_find_bao_service_detects_openbao_binary_name():
    svc_payload = {
        'items': [{'metadata': {'name': 'openbao', 'namespace': 'ns'},
                   'spec': {'ports': [{'port': 8200, 'protocol': 'TCP'}]}}],
    }

    def fake_run(cmd, *args, **kwargs):
        if cmd[:3] == ['kubectl', 'get', 'svc']:
            return _run_result(stdout=json.dumps(svc_payload))
        return _run_result(stdout='/usr/bin/openbao\n')

    with patch('channelmaster.bao_client.subprocess.run', side_effect=fake_run):
        svc = bao_client.find_bao_service()
    assert svc is not None
    assert svc.binary == 'openbao'


# ── profile_uses_bao ────────────────────────────────────────────────────────


def test_profile_uses_bao_true_when_configmap_has_openbao_auth():
    cm = {'data': {'channelmaster.yaml': yaml.safe_dump({'auth': {'mode': 'openbao'}})}}
    with patch('channelmaster.bao_client.subprocess.run',
               return_value=_run_result(stdout=json.dumps(cm))):
        assert bao_client.profile_uses_bao('tt-dev-team') is True


def test_profile_uses_bao_false_when_configmap_has_env_auth():
    cm = {'data': {'channelmaster.yaml': yaml.safe_dump({'auth': {'mode': 'env'}})}}
    with patch('channelmaster.bao_client.subprocess.run',
               return_value=_run_result(stdout=json.dumps(cm))):
        assert bao_client.profile_uses_bao('tt-dev-team') is False


def test_profile_uses_bao_false_when_configmap_missing():
    with patch('channelmaster.bao_client.subprocess.run',
               return_value=_run_result(returncode=1, stderr='not found')):
        assert bao_client.profile_uses_bao('nope') is False


def test_profile_uses_bao_not_confused_by_unrelated_mode_field():
    """profile_uses_bao must scope structurally to auth.mode — a role-level
    `mode:` field or a free-text note mentioning openbao cannot trigger it."""
    config = {
        'auth': {'mode': 'env'},
        'roles': {
            'manager': {'mode': 'channels', 'some_note': 'mode: openbao (not real)'},
        },
    }
    cm = {'data': {'channelmaster.yaml': yaml.safe_dump(config)}}
    with patch('channelmaster.bao_client.subprocess.run',
               return_value=_run_result(stdout=json.dumps(cm))):
        assert bao_client.profile_uses_bao('tt-dev-team') is False


# ── put_token ───────────────────────────────────────────────────────────────


def test_put_token_invokes_kubectl_exec_with_stdin_token():
    svc = bao_client.BaoService(namespace='toptic', pod='openbao-0', port=8200, binary='bao')
    captured = {}

    def fake_run(cmd, *args, **kwargs):
        captured['cmd'] = cmd
        captured['input'] = kwargs.get('input')
        return _run_result()

    with patch('channelmaster.bao_client.subprocess.run', side_effect=fake_run):
        bao_client.put_token(svc, root_token='root-xyz', profile='p', role='r', token='tt_live_abc')

    cmd = captured['cmd']
    assert cmd[:6] == ['kubectl', '-n', 'toptic', 'exec', '-i', 'openbao-0']
    assert 'bao' in cmd and 'kv' in cmd and 'put' in cmd
    assert 'secret/channelmaster/p/agents/r' in cmd
    # Neither token may appear in argv: kubectl's and the pod's arguments
    # are visible to every user in `ps`. Both travel on stdin, the root
    # token as the first line, which the sh prelude reads into BAO_TOKEN.
    assert not any('tt_live_abc' in arg or 'root-xyz' in arg for arg in cmd)
    assert captured['input'] == 'root-xyz\ntt_live_abc'
    assert 'read -r BAO_TOKEN' in cmd[cmd.index('-c') + 1]


def test_put_token_raises_on_kubectl_failure():
    svc = bao_client.BaoService(namespace='ns', pod='p', port=8200, binary='bao')
    with patch('channelmaster.bao_client.subprocess.run',
               return_value=_run_result(returncode=1, stderr='permission denied')):
        with pytest.raises(bao_client.BaoError, match='permission denied'):
            bao_client.put_token(svc, root_token='rt', profile='p', role='r', token='t')


# ── _cli_push ───────────────────────────────────────────────────────────────


def test_cli_push_noop_when_profile_not_bao_backed(capsys):
    with patch('channelmaster.bao_client.profile_uses_bao', return_value=False):
        rc = bao_client._cli_push('some-profile', 'manager', 'channelmaster')
    assert rc == 0
    # Silent — nothing should be written because nothing needs to happen.
    assert capsys.readouterr().err == ''


def test_cli_push_fails_when_bao_mode_but_service_missing(capsys):
    with patch('channelmaster.bao_client.profile_uses_bao', return_value=True), \
         patch('channelmaster.bao_client.find_bao_service', return_value=None):
        rc = bao_client._cli_push('p', 'r', 'channelmaster')
    assert rc == 1
    assert 'OpenBao service not found' in capsys.readouterr().err


def test_cli_push_fails_when_stored_token_missing(capsys, tmp_path, monkeypatch):
    svc = bao_client.BaoService(namespace='ns', pod='openbao-0', port=8200, binary='bao')
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    with patch('channelmaster.bao_client.profile_uses_bao', return_value=True), \
         patch('channelmaster.bao_client.find_bao_service', return_value=svc):
        rc = bao_client._cli_push('p', 'r', 'channelmaster')
    assert rc == 2
    assert 'No stored token' in capsys.readouterr().err


def test_cli_push_succeeds_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    user_store.save('tt-dev-team', {'manager': 'tt_live_abc'})

    svc = bao_client.BaoService(namespace='toptic', pod='openbao-0', port=8200, binary='bao')
    put_calls: list[dict] = []

    def fake_put(service, root_token, profile, role, token):
        put_calls.append({
            'root_token': root_token,
            'profile': profile, 'role': role, 'token': token,
        })

    monkeypatch.setattr('sys.stdin.isatty', lambda: False)
    monkeypatch.setattr('sys.stdin', _StubStdin('root-xyz\n'))
    with patch('channelmaster.bao_client.profile_uses_bao', return_value=True), \
         patch('channelmaster.bao_client.find_bao_service', return_value=svc), \
         patch('channelmaster.bao_client.put_token', side_effect=fake_put):
        rc = bao_client._cli_push('tt-dev-team', 'manager', 'channelmaster')

    assert rc == 0
    assert put_calls == [{
        'root_token': 'root-xyz',
        'profile': 'tt-dev-team', 'role': 'manager', 'token': 'tt_live_abc',
    }]
    assert 'Pushed tt-dev-team/manager' in capsys.readouterr().err


def test_cli_push_reports_error_when_put_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    user_store.save('p', {'r': 'tok'})
    svc = bao_client.BaoService(namespace='ns', pod='openbao-0', port=8200, binary='bao')

    def boom(*a, **kw):
        raise bao_client.BaoError('write failed')

    monkeypatch.setattr('sys.stdin.isatty', lambda: False)
    monkeypatch.setattr('sys.stdin', _StubStdin('root\n'))
    with patch('channelmaster.bao_client.profile_uses_bao', return_value=True), \
         patch('channelmaster.bao_client.find_bao_service', return_value=svc), \
         patch('channelmaster.bao_client.put_token', side_effect=boom):
        rc = bao_client._cli_push('p', 'r', 'channelmaster')
    assert rc == 1
    assert 'write failed' in capsys.readouterr().err


# ── helpers ─────────────────────────────────────────────────────────────────


class _StubStdin:
    def __init__(self, data: str):
        self._data = data
    def readline(self) -> str:
        return self._data
    def isatty(self) -> bool:
        return False
