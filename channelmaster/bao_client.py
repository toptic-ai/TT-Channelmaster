"""OpenBao client for channelmaster deployments.

Thin wrapper around `kubectl exec ... bao kv {put,get}` used by both the
deploy tooling and `ttcm token set` to store per-role TT tokens at
secret/channelmaster/<profile>/agents/<role>.

Why kubectl exec instead of HTTP: the in-cluster Bao service is usually
not reachable from a developer workstation directly, and the deploy
tooling already establishes a kubectl context. Running the bao binary
inside the pod avoids linking against Bao's HTTP client and works with
both bao and vault.

All cluster probes parse `-o json` output — no regex over kubectl's
tabular format.
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass

import yaml

from channelmaster import user_store

logger = logging.getLogger(__name__)

DEFAULT_NAMESPACE = 'channelmaster'
DEFAULT_POD_NAME = 'openbao-0'
SECRET_PATH_TEMPLATE = 'secret/channelmaster/{profile}/agents/{role}'


class BaoError(Exception):
    """Raised on recoverable Bao-related failures (discovery, auth, writes)."""


@dataclass(frozen=True)
class BaoService:
    """Location of the in-cluster Bao service.

    Discovered from `kubectl get svc -A -o json`; only fields we need are
    captured. `binary` is resolved inside the pod because bao-vs-openbao
    naming depends on the image.
    """
    namespace: str
    pod: str
    port: int
    binary: str

    @property
    def address(self) -> str:
        return f'http://127.0.0.1:{self.port}'


def find_bao_service(pod_name: str = DEFAULT_POD_NAME) -> BaoService | None:
    """Discover the OpenBao service in the cluster, or return None.

    Looks for any Service whose name starts with 'openbao' and picks the
    first TCP port. Also probes the pod for the actual binary name.
    """
    try:
        result = subprocess.run(
            ['kubectl', 'get', 'svc', '-A', '-o', 'json'],
            capture_output=True, text=True, timeout=10, check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return None

    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None

    for svc in payload.get('items', []):
        name = svc.get('metadata', {}).get('name', '')
        if not name.startswith('openbao'):
            continue
        namespace = svc.get('metadata', {}).get('namespace', '')
        ports = svc.get('spec', {}).get('ports', []) or []
        port = next((p.get('port') for p in ports if p.get('protocol', 'TCP') == 'TCP'), None)
        if not namespace or not port:
            continue
        binary = _detect_binary(namespace, pod_name)
        return BaoService(namespace=namespace, pod=pod_name, port=int(port), binary=binary)

    return None


def _detect_binary(namespace: str, pod: str) -> str:
    """Return 'bao' or 'openbao' depending on what the pod ships."""
    try:
        result = subprocess.run(
            ['kubectl', '-n', namespace, 'exec', pod, '--',
             'sh', '-c', 'command -v bao || command -v openbao'],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return 'bao'
    path = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ''
    return os.path.basename(path) if path else 'bao'


def profile_uses_bao(profile: str, namespace: str = DEFAULT_NAMESPACE) -> bool:
    """True iff the profile's ConfigMap declares auth.mode=openbao.

    Parses the embedded channelmaster.yaml, not a grep over raw lines,
    so unrelated occurrences of `mode: openbao` can't false-match.
    Returns False if the ConfigMap or deployment don't exist.
    """
    configmap_name = f'{profile}-channelmaster-config'
    try:
        result = subprocess.run(
            ['kubectl', '-n', namespace, 'get', 'cm', configmap_name, '-o', 'json'],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    if result.returncode != 0:
        return False
    try:
        cm = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False
    raw_yaml = cm.get('data', {}).get('channelmaster.yaml', '')
    try:
        config = yaml.safe_load(raw_yaml) or {}
    except yaml.YAMLError:
        return False
    return config.get('auth', {}).get('mode') == 'openbao'


# Shell prelude run in the OpenBao pod: reads the root token off the first
# line of stdin, then execs the bao command given as "$0" "$@". Arguments of
# `kubectl exec` and of what it runs in the pod are visible to every user in
# `ps`, so neither token goes on a command line (deploy/common.sh's
# bao_pod_sh does the same). `read` stops at the newline, leaving the rest
# of stdin to bao.
_EXEC_WITH_TOKEN_FROM_STDIN = 'IFS= read -r BAO_TOKEN && export BAO_TOKEN && exec "$0" "$@"'


def put_token(service: BaoService,
              root_token: str,
              profile: str,
              role: str,
              token: str) -> None:
    """Write the per-role secret via `kubectl exec ... bao kv put`.

    Both tokens flow in on stdin, the root token as the first line and the
    TT token after it (`tt_token=-`), so neither appears in argv or in `ps`
    output.
    """
    path = SECRET_PATH_TEMPLATE.format(profile=profile, role=role)
    cmd = [
        'kubectl', '-n', service.namespace, 'exec', '-i', service.pod, '--',
        'env', f'BAO_ADDR={service.address}',
        'sh', '-c', _EXEC_WITH_TOKEN_FROM_STDIN,
        service.binary, 'kv', 'put', path, 'tt_token=-',
    ]
    stdin = f'{root_token}\n{token}'
    try:
        result = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired as e:
        raise BaoError(f"bao kv put timed out: {e}") from e
    if result.returncode != 0:
        raise BaoError(f"bao kv put failed: {result.stderr.strip() or result.stdout.strip()}")


def _cli_push(profile: str, role: str, namespace: str) -> int:
    """Push a stored token into Bao. No-ops cleanly when Bao isn't in use.

    Exit codes:
      0 — pushed, or intentionally skipped (no k8s deployment, or env-mode).
      1 — Bao is in use but something failed (discovery, auth, write).
      2 — stored token missing for this profile/role.
    """
    if not profile_uses_bao(profile, namespace):
        return 0

    service = find_bao_service()
    if service is None:
        print("OpenBao service not found in cluster — token saved locally only",
              file=sys.stderr)
        return 1

    try:
        stored = user_store.tokens_for(profile)
    except user_store.UserStoreError as e:
        print(f"Could not read stored token: {e}", file=sys.stderr)
        return 1
    token = stored.get(role)
    if not token:
        print(f"No stored token for {profile}/{role}", file=sys.stderr)
        return 2

    print(f"Profile '{profile}' uses OpenBao for auth.", file=sys.stderr)
    if sys.stdin.isatty():
        root = getpass.getpass("Bao root token: ")
    else:
        root = sys.stdin.readline().strip()
    if not root:
        print("No root token provided — skipping Bao push (saved locally only)",
              file=sys.stderr)
        return 1

    try:
        put_token(service, root_token=root, profile=profile, role=role, token=token)
    except BaoError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    print(f"Pushed {profile}/{role} to OpenBao. Run `ttcm restart` so the pod picks it up.",
          file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m channelmaster.bao_client',
        description='OpenBao operations for channelmaster token storage.',
    )
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_push = sub.add_parser(
        'push',
        help='Push a stored token for PROFILE/ROLE into the cluster Bao. '
             'Exits 0 with no write when the profile is not Bao-backed.',
    )
    p_push.add_argument('profile')
    p_push.add_argument('role')
    p_push.add_argument('--namespace', default=DEFAULT_NAMESPACE,
                        help=f'Channelmaster namespace (default: {DEFAULT_NAMESPACE})')

    args = parser.parse_args(argv)
    if args.cmd == 'push':
        return _cli_push(args.profile, args.role, args.namespace)
    return 1


if __name__ == '__main__':
    sys.exit(main())
