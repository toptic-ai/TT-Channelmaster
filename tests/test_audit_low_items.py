"""Low items of the channelmaster audit (task 202, finding 10; task 205): the agent's identity at boot, warnings for
unencrypted TT URLs, and the websockets logger kept above DEBUG."""
import logging
from unittest.mock import MagicMock

import httpx
import pytest

from channelmaster import main
from channelmaster.config import insecure_urls


def _response(status, username='tt-developer@jakob'):
    return MagicMock(status_code=status, json=lambda: {'data': {'username': username, 'display_name': 'Dev'}})


def test_identity_is_retried_while_toptic_ai_cant_answer(monkeypatch):
    answers = [httpx.ConnectError('down'), _response(502), _response(200)]

    def get(*args, **kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(main.httpx, 'get', get)
    waits = []
    assert main.resolve_identity('https://tt', 'token', sleep=waits.append) == {'username': 'tt-developer@jakob',
                                                                               'display_name': 'Dev'}
    assert waits == list(main.IDENTITY_RETRY_DELAYS_SECONDS[:2])


def test_a_refused_token_is_not_retried_and_a_server_that_stays_down_gives_up(monkeypatch):
    calls = []
    monkeypatch.setattr(main.httpx, 'get', lambda *a, **kw: calls.append(1) or _response(401))
    assert main.resolve_identity('https://tt', 'token', sleep=lambda s: None) is None
    assert len(calls) == 1

    calls.clear()
    monkeypatch.setattr(main.httpx, 'get', lambda *a, **kw: calls.append(1) or _response(503))
    assert main.resolve_identity('https://tt', 'token', sleep=lambda s: None) is None
    assert len(calls) == 1 + len(main.IDENTITY_RETRY_DELAYS_SECONDS)


@pytest.mark.parametrize('tt, warned', [
    ({'url': 'https://toptic.ai/api/v1', 'ws_url': 'wss://toptic.ai'}, []),
    ({'url': 'http://toptic.example/api/v1', 'ws_url': 'ws://toptic.example'},
     ['http://toptic.example/api/v1', 'ws://toptic.example']),
    ({'url': 'http://localhost:8000/api/v1', 'ws_url': 'ws://127.0.0.1:8000'}, []),
    # Inside the cluster or on the Docker host: no warning on every k3s boot
    ({'url': 'http://ai-helper.toptic.svc.cluster.local:8000/api/v1', 'ws_url': 'ws://ai-helper.toptic.svc:8000'}, []),
    ({'url': 'http://host.docker.internal:8000/api/v1', 'ws_url': 'ws://host.docker.internal:8000'}, []),
    ({'url': 'http://svc.example.com/api/v1', 'ws_url': 'wss://svc.example.com'}, ['http://svc.example.com/api/v1']),
])
def test_unencrypted_tt_urls_to_another_machine_are_named(tt, warned):
    assert insecure_urls(tt) == warned


def test_the_websockets_logger_stays_above_debug():
    """It would log the auth frame with the token at DEBUG."""
    assert logging.getLogger('websockets').getEffectiveLevel() >= logging.INFO
