"""User-level TT API token store.

Stores tokens keyed by profile → role at $XDG_CONFIG_HOME/ttcm/tokens.yaml
(default ~/.config/ttcm/tokens.yaml). Used by the deploy scripts and the
ttcm CLI so a developer doesn't get prompted on every deploy.

The file is mode 0600, the directory is mode 0700. Writes go through a
tempfile + rename so a crash mid-write can't leave a partial file. Profile
and role names are restricted to [A-Za-z0-9_.-]+ so they're safe as YAML
keys, filenames, and path components.
"""
from __future__ import annotations

import os
import re
import sys
import yaml
import tempfile

from pathlib import Path


_DIR_MODE = 0o700
_FILE_MODE = 0o600
_NAME_PATTERN = re.compile(r'^[A-Za-z0-9_.-]+$')


class UserStoreError(Exception):
    """Raised on malformed store file or invalid profile/role names."""


def store_path() -> Path:
    """Resolve the store path from XDG_CONFIG_HOME, recomputed on every call.

    Letting tests monkey-patch XDG_CONFIG_HOME keeps them isolated from the
    real user config dir without needing to reach into this module.
    """
    xdg = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(xdg) / 'ttcm' / 'tokens.yaml'


def _validate_name(kind: str, value: str) -> None:
    if not isinstance(value, str) or not _NAME_PATTERN.match(value):
        raise UserStoreError(
            f"Invalid {kind} name {value!r}: must match {_NAME_PATTERN.pattern}"
        )


def load() -> dict[str, dict[str, str]]:
    """Return {profile: {role: token}}. Empty dict if the file is missing."""
    path = store_path()
    if not path.exists():
        return {}
    try:
        with open(path) as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise UserStoreError(f"{path}: malformed YAML: {e}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise UserStoreError(f"{path}: top-level must be a mapping, got {type(data).__name__}")
    # Shallow type check. Don't validate value shapes here; callers get
    # whatever YAML decoded — any deep corruption will surface when they
    # try to use a non-string token.
    for profile, entries in data.items():
        if not isinstance(entries, dict):
            raise UserStoreError(
                f"{path}: profile {profile!r} must be a mapping, got {type(entries).__name__}"
            )
    return data


def tokens_for(profile: str) -> dict[str, str]:
    """Return {role: token} for a profile, or {} if the profile is absent."""
    _validate_name("profile", profile)
    return dict(load().get(profile, {}))


def list_profiles() -> dict[str, list[str]]:
    """Return {profile: [sorted role names]} for everything stored."""
    return {profile: sorted(roles.keys()) for profile, roles in load().items()}


def _atomic_write(data: dict[str, dict[str, str]]) -> None:
    path = store_path()
    path.parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
    # Re-assert dir mode in case it existed with wider perms.
    try:
        os.chmod(path.parent, _DIR_MODE)
    except OSError:
        pass

    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tokens-", suffix=".yaml")
    try:
        os.chmod(tmp, _FILE_MODE)
        with os.fdopen(fd, 'w') as f:
            yaml.safe_dump(data, f, default_flow_style=False, sort_keys=True)
        os.rename(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save(profile: str, role_tokens: dict[str, str]) -> None:
    """Merge role_tokens into the given profile."""
    _validate_name("profile", profile)
    for role in role_tokens:
        _validate_name("role", role)

    data = load()
    data.setdefault(profile, {}).update(role_tokens)
    _atomic_write(data)


def delete_role(profile: str, role: str) -> bool:
    """Remove one role from a profile. Returns True if removed, False if absent.

    If removing the role leaves the profile empty, the profile is dropped too
    so `list_profiles` doesn't show phantom entries.
    """
    _validate_name("profile", profile)
    _validate_name("role", role)
    data = load()
    if profile not in data or role not in data[profile]:
        return False
    del data[profile][role]
    if not data[profile]:
        del data[profile]
    _atomic_write(data)
    return True


# CLI
def _cli_list() -> int:
    profiles = list_profiles()
    if not profiles:
        print("No stored tokens.")
        return 0
    for profile in sorted(profiles):
        print(f"{profile}:")
        for role in profiles[profile]:
            print(f"  {role}")
    return 0


def _cli_set(profile: str, role: str) -> int:
    """Store a token for profile/role. Reads from stdin (getpass if tty)."""
    import getpass
    if sys.stdin.isatty():
        token = getpass.getpass(f"Token for {profile}/{role}: ")
    else:
        token = sys.stdin.readline()
    token = token.strip()
    if not token:
        print("Aborted: empty token.", file=sys.stderr)
        return 1
    save(profile, {role: token})
    print(f"Saved {profile}/{role}")
    return 0


def _cli_unset(profile: str, role: str) -> int:
    if delete_role(profile, role):
        print(f"Removed {profile}/{role}")
        return 0
    print(f"No such entry: {profile}/{role}", file=sys.stderr)
    return 1


def _cli_get_tokens(profile: str) -> int:
    """Print role=token lines for bash consumption. Silent if profile empty."""
    for role, token in sorted(tokens_for(profile).items()):
        print(f"{role}={token}")
    return 0


def _cli_save_tokens(profile: str) -> int:
    """Read role=token lines from stdin and merge into profile."""
    role_tokens: dict[str, str] = {}
    for line in sys.stdin:
        line = line.rstrip('\n')
        if not line:
            continue
        if '=' not in line:
            print(f"Ignoring line without '=': {line!r}", file=sys.stderr)
            continue
        role, _, token = line.partition('=')
        role_tokens[role] = token
    if not role_tokens:
        return 0
    save(profile, role_tokens)
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(
        prog='python -m channelmaster.user_store',
        description='Manage ~/.config/ttcm/tokens.yaml',
    )
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list', help='Show stored profiles and their roles')
    p_set = sub.add_parser('set', help='Store a token for profile/role')
    p_set.add_argument('profile')
    p_set.add_argument('role')
    p_unset = sub.add_parser('unset', help='Remove a token for profile/role')
    p_unset.add_argument('profile')
    p_unset.add_argument('role')
    p_get = sub.add_parser('get-tokens',
                           help='Print role=token lines for a profile (bash-friendly)')
    p_get.add_argument('profile')
    p_save = sub.add_parser('save-tokens',
                            help='Read role=token lines from stdin and save to profile')
    p_save.add_argument('profile')

    args = parser.parse_args(argv)
    try:
        if args.cmd == 'list':
            return _cli_list()
        if args.cmd == 'set':
            return _cli_set(args.profile, args.role)
        if args.cmd == 'unset':
            return _cli_unset(args.profile, args.role)
        if args.cmd == 'get-tokens':
            return _cli_get_tokens(args.profile)
        if args.cmd == 'save-tokens':
            return _cli_save_tokens(args.profile)
    except UserStoreError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 1


if __name__ == '__main__':
    sys.exit(main())
