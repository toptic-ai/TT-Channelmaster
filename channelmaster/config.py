"""Configuration loading and validation for TT-Channelmaster."""

import logging
import os
import re

from urllib.parse import urlparse, urlunparse

import yaml

from channelmaster import heartbeat as heartbeat_module
from channelmaster.config_paths import ConfigPathError, mcp_arg_path

logger = logging.getLogger(__name__)


class ConfigError(Exception):
    pass


_VALID_RUNTIMES = ('claude-code', 'python')
# The agent workdir's subdirectory sync_documents keeps TT's documents in.
# A repo cloned there, or into the workdir itself, would hold the synced
# documents and their sync state, so such repo paths are refused.
DOCUMENTS_DIR_NAME = 'documents'
_GIT_SUFFIX = '.git'


def repo_dir_name(repo: dict) -> str:
    """The workdir subdirectory a `repos:` entry is cloned into.

    Its `path`, or else the name git itself would pick: the last component
    of the URL without `.git` (`git@host:org/repo.git` → `repo`). Bootstrap
    passes it to `git clone` explicitly, so clone, cleanup and the session's
    start directory all use the same directory.
    """
    if repo.get('path'):
        return os.path.normpath(repo['path'])
    name = repo['url'].rstrip('/')
    if name.endswith(_GIT_SUFFIX):
        name = name[:-len(_GIT_SUFFIX)]
    return re.split(r'[/:]', name)[-1]


def resolve_mcp_server_args(spec: dict, config_dir: str) -> dict:
    """A copy of an `mcp_servers` spec whose args name config-folder files by absolute path.

    Claude Code starts the server in the agent's workdir, so a script written
    as `mcp/deploy.py` would be looked up there and missed; skills and plugins
    already resolve against the config folder. Which args count as paths is
    decided by config_paths.mcp_arg_path, the rule the extension bundle uses to
    decide what ships to k3s, so flags, absolute paths and plain values pass
    through unchanged. The given spec is not touched.

    An arg that rule refuses (it leaves the config folder, or is missing below
    mcp/) is passed on as written, with a warning: both deploys already stop on
    it, and refusing the whole config here would stop every role over one
    server, where a missing skill only stops that role's extensions.
    """
    resolved = dict(spec)
    args = spec.get('args')
    if not isinstance(args, list):
        return resolved
    resolved_args = []
    for arg in args:
        try:
            inside = mcp_arg_path(arg, config_dir)
        except ConfigPathError as e:
            logger.warning(f"mcp_servers arg '{arg}' {e}; passing it on as written")
            inside = None
        if inside is not None:
            arg = os.path.abspath(os.path.join(config_dir, inside))
        resolved_args.append(arg)
    resolved['args'] = resolved_args
    return resolved


_VALID_CLAUDE_MODES = ('on_demand', 'channels')
# Profile keys the user token store AND docker compose project name AND
# kubernetes resource name prefix. Tightest constraint wins: docker compose
# requires lowercase alnum + `_-`, kubernetes DNS-1123 requires lowercase
# alnum + `-`, must start with alnum. Intersect: lowercase alnum + `-`,
# starting with alnum. Underscores are common in docker project names but
# illegal in k8s names, so we exclude them to keep one profile working on
# both backends without surprise.
_PROFILE_NAME_PATTERN = re.compile(r'^[a-z0-9][a-z0-9-]*$')
_WEEKDAY_MAP = {
    'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3,
    'fri': 4, 'sat': 5, 'sun': 6,
}
_VALID_WAKE_ON = {
    'dm_received',          # DM from any user (needs TT group_type support)
    'mention',              # @agent_name in a message
    'message_received',     # any message in a group the agent is in
    'reaction_received',    # emoji reaction on a message
    'post_request',         # topic post assigned to this agent as responder
    'task_assigned',        # task assigned to this agent
    'task_commented',       # comment on a task assigned to this agent
    'task_created',         # any task created in the project
    'task_completed',       # any task moved to done
    'task_any',             # any task event
    'notification',         # TT notification
}


def parse_restart_at(restart_at: str):
    """Parse restart_at into (weekdays, monthday, hour, minute).

    Supported formats:
        "04:00"              — daily at 04:00 UTC
        "Mon 04:00"          — weekly on Monday at 04:00
        "Mon,Thu 04:00"      — on Mondays and Thursdays at 04:00
        "1st 04:00"          — monthly on the 1st at 04:00

    weekdays: set of ints (0=Mon..6=Sun), or None for daily/monthly.
    monthday: int 1-31, or None for daily/weekly.
    """
    parts = restart_at.strip().split()
    if len(parts) == 1:
        hh, mm = parts[0].split(':')
        return None, None, int(hh), int(mm)
    if len(parts) == 2:
        schedule, time_str = parts
        hh, mm = time_str.split(':')
        hour, minute = int(hh), int(mm)
        if schedule.rstrip('stndrh').isdigit():
            day = int(schedule.rstrip('stndrh'))
            if not 1 <= day <= 31:
                raise ValueError(f"Invalid monthday in restart_at: {restart_at!r}")
            return None, day, hour, minute
        weekdays = set()
        for name in schedule.split(','):
            name_lower = name.strip().lower()[:3]
            if name_lower in _WEEKDAY_MAP:
                weekdays.add(_WEEKDAY_MAP[name_lower])
        if weekdays:
            return weekdays, None, hour, minute
    raise ValueError(f"Invalid restart_at format: {restart_at!r}")


# Hosts a plain http:// or ws:// URL may name without a warning: the traffic doesn't leave the machine, or stays inside
# the cluster or Docker host. Warning on those would fire on every k3s boot and teach people to ignore it.
LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1', 'host.docker.internal'})
CLUSTER_HOST_SUFFIXES = ('.svc', '.svc.cluster.local')


def is_internal_host(host: str | None) -> bool:
    """Whether ``host`` is this machine, the Docker host, or a Kubernetes service."""
    host = (host or '').lower()
    return host in LOCAL_HOSTS or host.endswith(CLUSTER_HOST_SUFFIXES)


def insecure_urls(tt: dict) -> list[str]:
    """The TT URLs (url, ws_url) that would send the agents' tokens unencrypted: http:// or ws:// to another
    machine (channelmaster audit, finding 10)."""
    found = []
    for key in ('url', 'ws_url'):
        parsed = urlparse(tt.get(key) or '')
        if parsed.scheme in ('http', 'ws') and not is_internal_host(parsed.hostname):
            found.append(tt[key])
    return found


def derive_ws_url(url: str) -> str:
    """Derive a WebSocket base URL from the REST API URL.

    Strips any path component (the TT REST API lives at /api/v1 but the
    WebSocket endpoint is served from the host root at /ws/events/).
    """
    parsed = urlparse(url)
    scheme = 'wss' if parsed.scheme == 'https' else 'ws'
    # Drop path, params, query, fragment — we only want scheme://netloc.
    return urlunparse((scheme, parsed.netloc, '', '', '', ''))


def load_config(path='channelmaster.yaml'):
    """Load and validate the YAML configuration.

    Environment variables override config values:
        TT_URL          → tt.url
        TT_WS_URL       → tt.ws_url
        OPENBAO_ADDR    → auth.openbao.addr

    Raises ConfigError on missing file or invalid content. Callers are
    responsible for translating ConfigError into a process exit if desired.
    """
    path = os.path.abspath(path)
    if not os.path.exists(path):
        raise ConfigError(f"Config not found: {path}")

    with open(path) as f:
        config = yaml.safe_load(f) or {}

    # Apply environment overrides.
    tt = config.setdefault('tt', {})
    if os.environ.get('TT_URL'):
        tt['url'] = os.environ['TT_URL']
    if os.environ.get('TT_WS_URL'):
        tt['ws_url'] = os.environ['TT_WS_URL']

    auth = config.setdefault('auth', {})
    if auth.get('mode') == 'openbao':
        bao = auth.setdefault('openbao', {})
        if os.environ.get('OPENBAO_ADDR'):
            bao['addr'] = os.environ['OPENBAO_ADDR']

    # Derive ws_url from tt.url if not explicitly set.
    if 'ws_url' not in tt and 'url' in tt:
        tt['ws_url'] = derive_ws_url(tt['url'])

    # Resolve file references: load role_file and include_files content.
    # Paths are relative to the config file's directory, so each config
    # folder is self-contained (e.g., ../shared/coding-standards.md works).
    config_dir = os.path.dirname(path)
    for name, agent in config.get('roles', {}).items():
        # Stash config_dir so bootstrap can resolve skill/plugin paths relative
        # to the config folder without re-plumbing the path through the stack.
        agent['_config_dir'] = config_dir

        role_file = agent.get('role_file')
        if role_file:
            role_path = os.path.join(config_dir, role_file)
            if not os.path.exists(role_path):
                raise ConfigError(
                    f"Agent '{name}' role_file not found: {role_path}"
                )
            with open(role_path) as f:
                agent['role'] = f.read()

        include_files = agent.get('include_files', [])
        if include_files:
            if not isinstance(include_files, list):
                raise ConfigError(f"Agent '{name}' include_files must be a list")
            loaded = []
            for inc in include_files:
                inc_path = os.path.join(config_dir, inc)
                if not os.path.exists(inc_path):
                    raise ConfigError(
                        f"Agent '{name}' include_file not found: {inc_path}"
                    )
                with open(inc_path) as f:
                    loaded.append(f.read())
            agent['_included_content'] = loaded

    _validate(config)

    # After validation, which guarantees every mcp_servers entry is a dict.
    for agent in config['roles'].values():
        mcp_servers = agent.get('mcp_servers')
        if mcp_servers:
            resolved_servers = {}
            for srv_name, spec in mcp_servers.items():
                resolved_servers[srv_name] = resolve_mcp_server_args(spec, config_dir)
            agent['mcp_servers'] = resolved_servers

    logger.info(f"Loaded config from {path}")
    return config


def _validate(config):
    """Validate required config fields."""
    tt = config.get('tt', {})
    if not tt.get('url'):
        raise ConfigError("tt.url is required")

    profile = config.get('profile')
    if profile is not None:
        if not isinstance(profile, str):
            raise ConfigError(
                f"profile must be a string, got {type(profile).__name__}"
            )
        if not _PROFILE_NAME_PATTERN.match(profile):
            raise ConfigError(
                f"profile {profile!r} is invalid — lowercase letters, digits, "
                f"and hyphens only, must start with alnum (constrained by "
                f"docker compose project + kubernetes resource naming rules)"
            )

    bus = config.get('bus', {})
    if bus and not isinstance(bus, dict):
        raise ConfigError("bus section must be a dict")
    if 'socket_dir' in bus and not isinstance(bus['socket_dir'], str):
        raise ConfigError("bus.socket_dir must be a string")

    agents = config.get('roles', {})
    if not agents:
        raise ConfigError("At least one agent must be defined")

    for name, agent in agents.items():
        runtime = agent.get('runtime', 'claude-code')
        if runtime not in _VALID_RUNTIMES:
            raise ConfigError(f"Agent '{name}' has unknown runtime: {runtime}")
        if runtime == 'claude-code':
            mode = agent.get('mode', 'channels')
            if mode not in _VALID_CLAUDE_MODES:
                raise ConfigError(
                    f"Agent '{name}' has unsupported claude-code mode '{mode}'. "
                    f"Supported: {', '.join(_VALID_CLAUDE_MODES)}."
                )
        wake_on = agent.get('wake_on')
        if wake_on is not None:
            if not isinstance(wake_on, list):
                raise ConfigError(f"Agent '{name}' wake_on must be a list")
            unknown = set(wake_on) - _VALID_WAKE_ON
            if unknown:
                raise ConfigError(
                    f"Agent '{name}' has unknown wake_on triggers: {', '.join(sorted(unknown))}. "
                    f"Valid: {', '.join(sorted(_VALID_WAKE_ON))}"
                )
        restart_at = agent.get('restart_at')
        if restart_at is not None:
            if not isinstance(restart_at, str):
                raise ConfigError(
                    f"Agent '{name}' has invalid restart_at '{restart_at}' "
                    f"(expected string, got {type(restart_at).__name__})"
                )
            try:
                _, _, hh, mm = parse_restart_at(restart_at)
            except (ValueError, IndexError) as e:
                raise ConfigError(
                    f"Agent '{name}' has invalid restart_at '{restart_at}': {e} "
                    f"(expected 'HH:MM', 'Mon HH:MM', 'Mon,Thu HH:MM', or '1st HH:MM', UTC)"
                )
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ConfigError(
                    f"Agent '{name}' has invalid restart_at '{restart_at}' "
                    f"(hour must be 0-23, minute 0-59)"
                )
        context = agent.get('context')
        if context is not None and not isinstance(context, dict):
            raise ConfigError(f"Agent '{name}' context must be a dict")
        if runtime == 'claude-code' and not agent.get('role'):
            raise ConfigError(
                f"Agent '{name}' missing role (set 'role:' or 'role_file:')"
            )
        if runtime == 'python':
            command = agent.get('command')
            valid_list = isinstance(command, list) and command and all(isinstance(c, str) for c in command)
            if not (isinstance(command, str) and command.strip()) and not valid_list:
                raise ConfigError(
                    f"Agent '{name}' runtime python needs 'command' "
                    f"(a command line string or a list of arguments)"
                )
        test_command = agent.get('test_command')
        if test_command is not None and not isinstance(test_command, str):
            raise ConfigError(f"Agent '{name}' test_command must be a string")
        principal_user = agent.get('principal_user')
        if principal_user is not None and not isinstance(principal_user, str):
            raise ConfigError(f"Agent '{name}' principal_user must be a string")

        project_dir = agent.get('project_dir')
        if project_dir is not None:
            if not isinstance(project_dir, str):
                raise ConfigError(
                    f"Agent '{name}' project_dir must be a string, got {type(project_dir).__name__}"
                )
            if not project_dir.startswith('/'):
                raise ConfigError(
                    f"Agent '{name}' project_dir must be an absolute path, got {project_dir!r}"
                )
            # Characters that would either escape a markdown backtick span in
            # the generated CLAUDE.md or open a shell-interpolation vector in
            # tooling that consumes the path via a shell. Reject at load.
            forbidden = set('`"$\n\r\0')
            if any(ch in forbidden for ch in project_dir):
                raise ConfigError(
                    f"Agent '{name}' project_dir contains forbidden characters "
                    f"(backtick, quote, dollar, newline, null): {project_dir!r}"
                )
            if agent.get('repos'):
                logger.warning(
                    "Agent '%s' has both project_dir and repos configured — "
                    "project_dir is an attached host folder, repos clone into the "
                    "managed workdir; unusual combination.",
                    name,
                )

        for repo in agent.get('repos') or []:
            if not isinstance(repo, dict) or not repo.get('url'):
                raise ConfigError(f"Agent '{name}' repos entries need a 'url'")
            repo_path = repo_dir_name(repo)
            if not repo_path or repo_path == os.curdir or repo_path == DOCUMENTS_DIR_NAME \
                    or repo_path.startswith(DOCUMENTS_DIR_NAME + os.sep):
                raise ConfigError(
                    f"Agent '{name}' repo directory {repo_path!r} would put the "
                    f"synced '{DOCUMENTS_DIR_NAME}/' directory inside a repo; "
                    f"use a subdirectory of the workdir other than '{DOCUMENTS_DIR_NAME}'"
                )

        # Extension points for per-role MCP servers, skills, and plugins.
        # All three are copy-on-bootstrap into the agent's workdir/.claude tree
        # so the agent is self-contained. Validated here with enough structure
        # that typos fail fast at config load, not deep in bootstrap.

        mcp_servers = agent.get('mcp_servers')
        if mcp_servers is not None:
            if not isinstance(mcp_servers, dict):
                raise ConfigError(
                    f"Agent '{name}' mcp_servers must be a dict (name → server spec)"
                )
            for srv_name, spec in mcp_servers.items():
                if not isinstance(spec, dict):
                    raise ConfigError(
                        f"Agent '{name}' mcp_servers.{srv_name} must be a dict"
                    )
                if 'command' not in spec:
                    raise ConfigError(
                        f"Agent '{name}' mcp_servers.{srv_name} missing 'command'"
                    )

        skills = agent.get('skills')
        if skills is not None:
            if not isinstance(skills, list):
                raise ConfigError(f"Agent '{name}' skills must be a list of paths")
            for skill_path in skills:
                if not isinstance(skill_path, str):
                    raise ConfigError(
                        f"Agent '{name}' skills entries must be string paths, "
                        f"got {type(skill_path).__name__}"
                    )

        plugins = agent.get('plugins')
        if plugins is not None:
            if not isinstance(plugins, list):
                raise ConfigError(f"Agent '{name}' plugins must be a list of paths")
            for plugin_path in plugins:
                if not isinstance(plugin_path, str):
                    raise ConfigError(
                        f"Agent '{name}' plugins entries must be string paths, "
                        f"got {type(plugin_path).__name__}"
                    )

        # Heartbeat config: legacy bare-cron string (on_demand only) stays valid
        # without ceremony so existing report-bot / security-bot configs keep
        # working. New list/dict form goes through validate_entry which checks
        # cadence syntax, prompt_file shape, hours window, and timezone.
        raw_hb = agent.get('heartbeat')
        if raw_hb is not None and not isinstance(raw_hb, str):
            try:
                entries = heartbeat_module.normalize_entries(raw_hb, role_name=name)
            except heartbeat_module.HeartbeatConfigError as e:
                raise ConfigError(str(e))
            for idx, entry in enumerate(entries):
                try:
                    heartbeat_module.validate_entry(entry, role_name=name, idx=idx)
                except heartbeat_module.HeartbeatConfigError as e:
                    raise ConfigError(str(e))
                # When the deploy script has already baked the prompt
                # content into the yaml (k8s path, where the ConfigMap only
                # carries channelmaster.yaml — same pattern as role_file
                # inlining), trust it and skip the disk check entirely.
                # For host runs the bake happens here, so hot-reload of
                # prompt files still works.
                if entry.get('_prompt_content'):
                    continue
                prompt_file = entry['prompt_file']
                agent_config_dir = agent.get('_config_dir', '')
                prompt_path = os.path.join(agent_config_dir, prompt_file)
                if not os.path.exists(prompt_path):
                    raise ConfigError(
                        f"Agent '{name}' heartbeat[{idx}] prompt_file "
                        f"not found: {prompt_path}"
                    )
                with open(prompt_path) as f:
                    entry['_prompt_content'] = f.read()
            # Stash the normalized list back so main.py reads one shape.
            agent['heartbeat'] = entries
