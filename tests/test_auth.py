"""Tests for TokenManager: thread-safe cache, invalidate API, and
specific error handling for OpenBao schema mismatches.
"""

import threading

import pytest

from channelmaster.auth import AuthError, TokenManager


def _make_env_manager(monkeypatch, **tokens):
    for k, v in tokens.items():
        monkeypatch.setenv(k, v)
    return TokenManager({'mode': 'env'})


def test_env_token_round_trip(monkeypatch):
    mgr = _make_env_manager(monkeypatch, TT_TOKEN_TT_MANAGER='abc123')
    assert mgr.get_token('tt-manager') == 'abc123'


def test_env_token_uppercase_and_dash_to_underscore(monkeypatch):
    mgr = _make_env_manager(monkeypatch, TT_TOKEN_TT_DEVELOPER='dev-token')
    assert mgr.get_token('tt-developer') == 'dev-token'


def test_env_token_missing_raises(monkeypatch):
    monkeypatch.delenv('TT_TOKEN_NOPE', raising=False)
    mgr = TokenManager({'mode': 'env'})
    with pytest.raises(AuthError):
        mgr.get_token('nope')


def test_invalidate_forces_refetch(monkeypatch):
    monkeypatch.setenv('TT_TOKEN_TT_MANAGER', 'first')
    mgr = TokenManager({'mode': 'env'})
    assert mgr.get_token('tt-manager') == 'first'
    # Rotate the env var — cached value would still be returned without invalidate.
    monkeypatch.setenv('TT_TOKEN_TT_MANAGER', 'second')
    assert mgr.get_token('tt-manager') == 'first'  # cached
    mgr.invalidate('tt-manager')
    assert mgr.get_token('tt-manager') == 'second'


def test_invalidate_missing_agent_is_noop(monkeypatch):
    mgr = TokenManager({'mode': 'env'})
    # Should not raise even for an agent that was never cached.
    mgr.invalidate('who-dis')


def test_concurrent_get_token_is_safe(monkeypatch):
    # Concurrent get_token calls must not corrupt the cache.
    for i in range(10):
        monkeypatch.setenv(f'TT_TOKEN_AGENT_{i}', f'tok-{i}')
    mgr = TokenManager({'mode': 'env'})
    results = {}
    errors = []

    def worker(i):
        try:
            # Interleave reads and invalidations to exercise the lock.
            for _ in range(50):
                results[i] = mgr.get_token(f'agent-{i}')
                mgr.invalidate(f'agent-{i}')
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    for i in range(10):
        assert results[i] == f'tok-{i}'


# ── OpenBao schema error handling ────────────────────────────────────────────


class _FakeBaoClient:
    """Minimal hvac stand-in that returns a configurable secret payload."""

    def __init__(self, payload):
        self._payload = payload
        self.token = 'fake'

        class _KVv2:
            def __init__(self, outer):
                self._outer = outer

            def read_secret_version(self, path):
                return self._outer._payload

        class _Secrets:
            def __init__(self, outer):
                self.kv = type('KV', (), {'v2': _KVv2(outer)})()

        self.secrets = _Secrets(self)

    def is_authenticated(self):
        return True


def test_openbao_missing_tt_token_key_raises_auth_error(monkeypatch):
    mgr = TokenManager({'mode': 'openbao', 'openbao': {'addr': 'http://fake'}})
    # Inject a fake client that returns a payload missing tt_token.
    fake = _FakeBaoClient({'data': {'data': {'other_field': 'x'}}})
    monkeypatch.setattr(mgr, '_get_bao_client', lambda: fake)
    with pytest.raises(AuthError, match='tt_token'):
        mgr.get_token('tt-manager')


def test_openbao_malformed_schema_raises_auth_error(monkeypatch):
    mgr = TokenManager({'mode': 'openbao', 'openbao': {'addr': 'http://fake'}})
    # Wrong nesting (kv-v1 shape).
    fake = _FakeBaoClient({'data': {'tt_token': 'leaked'}})
    monkeypatch.setattr(mgr, '_get_bao_client', lambda: fake)
    with pytest.raises(AuthError):
        mgr.get_token('tt-manager')
