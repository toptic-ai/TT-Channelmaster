"""Token management for TT-Channelmaster agents.

Supports three modes:
- openbao: K8s auth or token auth against OpenBao
- local: token files on disk
- env: tokens from environment variables (TT_TOKEN_{AGENT_NAME})

The cache is thread-safe and supports explicit invalidation so the
EventRouter can force a refetch after a 401.
"""

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

TOKEN_CACHE_TTL = 45 * 60  # 45 minutes


class AuthError(Exception):
    pass


class TokenManager:
    def __init__(self, config):
        self.mode = config.get('mode', 'env')
        self._cache = {}  # agent_name -> (token, timestamp)
        self._lock = threading.RLock()

        if self.mode == 'openbao':
            self._bao_config = config.get('openbao', {})
            self._bao_client = None
            self._bao_client_time = 0
        elif self.mode == 'local':
            self._token_dir = config.get('token_dir', './tokens/')
        elif self.mode == 'env':
            pass
        else:
            raise AuthError(f"Unknown auth mode: {self.mode}")

    def get_token(self, agent_name):
        """Get the TT API token for an agent. Cached with TTL."""
        with self._lock:
            cached = self._cache.get(agent_name)
            if cached and (time.time() - cached[1]) < TOKEN_CACHE_TTL:
                return cached[0]

        # Fetch outside the lock so slow backends don't block other agents.
        if self.mode == 'openbao':
            token = self._get_openbao_token(agent_name)
        elif self.mode == 'local':
            token = self._get_local_token(agent_name)
        elif self.mode == 'env':
            token = self._get_env_token(agent_name)
        else:
            raise AuthError(f"Unknown auth mode: {self.mode}")

        with self._lock:
            self._cache[agent_name] = (token, time.time())
        return token

    def invalidate(self, agent_name: str) -> None:
        """Forget any cached token for this agent so the next get_token refetches."""
        with self._lock:
            self._cache.pop(agent_name, None)

    def _get_env_token(self, agent_name):
        """Read token from environment: TT_TOKEN_TT_MANAGER, TT_TOKEN_TT_DEVELOPER, etc."""
        env_key = f"TT_TOKEN_{agent_name.upper().replace('-', '_')}"
        token = os.environ.get(env_key, '').strip()
        if not token:
            raise AuthError(f"Token not found in env var {env_key}")
        logger.info(f"Loaded token for {agent_name} from env")
        return token

    def _get_local_token(self, agent_name):
        """Read token from file: {token_dir}/{agent_name}.token"""
        path = os.path.join(self._token_dir, f"{agent_name}.token")
        if not os.path.exists(path):
            raise AuthError(f"Token file not found: {path}")
        with open(path) as f:
            token = f.read().strip()
        if not token:
            raise AuthError(f"Token file is empty: {path}")
        logger.info(f"Loaded token for {agent_name} from {path}")
        return token

    def _get_bao_client(self):
        """Get or create an authenticated OpenBao client. Re-authenticates after TTL."""
        with self._lock:
            if self._bao_client and (time.time() - self._bao_client_time) < TOKEN_CACHE_TTL:
                return self._bao_client

            if self._bao_client:
                logger.info("OpenBao client lease expired, re-authenticating")
                self._bao_client = None

            try:
                import hvac
            except ImportError:
                raise AuthError("hvac package required for OpenBao mode: pip install hvac")

            addr = os.environ.get('OPENBAO_ADDR', self._bao_config.get('addr', 'http://openbao:8200'))
            auth_method = self._bao_config.get('auth_method', 'token')

            client = hvac.Client(url=addr)

            if auth_method == 'kubernetes':
                jwt_path = '/var/run/secrets/kubernetes.io/serviceaccount/token'
                try:
                    with open(jwt_path) as f:
                        jwt = f.read().strip()
                except FileNotFoundError:
                    raise AuthError(f"K8s ServiceAccount JWT not found at {jwt_path}")
                role = self._bao_config.get('role', 'channelmaster')
                login_resp = client.auth.kubernetes.login(role=role, jwt=jwt)
                client.token = login_resp['auth']['client_token']
                logger.info(f"Authenticated to OpenBao at {addr} via K8s auth (role={role})")
            elif auth_method == 'token':
                token = os.environ.get('BAO_TOKEN', self._bao_config.get('token', ''))
                if not token:
                    raise AuthError("OpenBao token auth requires BAO_TOKEN env var")
                client.token = token
                logger.info(f"Authenticated to OpenBao at {addr} via token auth")
            else:
                raise AuthError(f"Unknown OpenBao auth method: {auth_method}")

            if not client.is_authenticated():
                raise AuthError("OpenBao authentication failed")

            self._bao_client = client
            self._bao_client_time = time.time()
            return client

    def _get_openbao_token(self, agent_name):
        """Read agent TT token from OpenBao. Retries once on transient failure."""
        path_template = self._bao_config.get('path_template', 'agents/{agent_name}')
        path = path_template.replace('{agent_name}', agent_name)

        for attempt in range(2):
            try:
                client = self._get_bao_client()
                secret = client.secrets.kv.v2.read_secret_version(path=path)
            except AuthError:
                raise
            except Exception as e:
                if attempt == 0:
                    logger.warning(f"OpenBao read failed for {agent_name}, retrying: {e}")
                    with self._lock:
                        self._bao_client = None
                    continue
                raise AuthError(f"Failed to read token for {agent_name}: {e}")

            # Parse kv-v2 response: {'data': {'data': {'tt_token': '...'}}}.
            try:
                data = secret['data']['data']
            except (KeyError, TypeError) as e:
                raise AuthError(
                    f"Unexpected OpenBao secret shape for {agent_name} "
                    f"(expected kv-v2 with data.data.tt_token): {e}"
                )
            if not isinstance(data, dict):
                raise AuthError(
                    f"Unexpected OpenBao secret payload for {agent_name}: not a dict"
                )
            token = data.get('tt_token', '')
            if not token:
                raise AuthError(f"No tt_token in OpenBao at secret/{path}")
            logger.info(f"Loaded token for {agent_name} from OpenBao")
            return token
