#!/usr/bin/env python3
"""TT-Channelmaster — event-driven AI agent orchestrator for toptic.ai."""

import argparse
import logging
import os
import signal
import sys
import time
from collections import deque
from datetime import datetime, timezone

from croniter import croniter
import httpx

from channelmaster.auth import TokenManager
from channelmaster.channel_bus import UnsafeDirectoryError, ensure_private_dir
from channelmaster.bootstrap import DEFAULT_MCP_CHANNEL_SERVER_PATH, DEFAULT_MCP_SERVER_PATH, Bootstrap
from channelmaster.config import ConfigError, insecure_urls, load_config, parse_restart_at, repo_dir_name
from channelmaster.event_queue import EventQueue
from channelmaster.event_router import Classification, EventRouter, Urgency
from channelmaster.heartbeat import (
    HeartbeatConfigError,
    HeartbeatState,
    in_hours_window,
    cadence_anchor,
    in_weekday_set,
    initial_at_anchor,
    is_due,
    is_due_at,
    load_prompt,
    parse_at_time,
    parse_cadence,
    parse_hours_window,
    parse_weekdays,
    resolve_timezone,
)
from channelmaster.session import SessionManager

logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO').upper(),
                    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
                    datefmt='%Y-%m-%d %H:%M:%S')
logger = logging.getLogger('channelmaster')
# The websockets library logs every frame at DEBUG, the auth frame with its token included: never below INFO, also
# with LOG_LEVEL=DEBUG (channelmaster audit, finding 10)
logging.getLogger('websockets').setLevel(max(logging.INFO, logging.getLogger().getEffectiveLevel()))

# Reading an agent's identity at boot (GET /me/): retried while toptic.ai can't answer, waiting this long before each
IDENTITY_RETRY_DELAYS_SECONDS = (2, 4, 8, 16)


def resolve_identity(tt_url: str, token: str, sleep=time.sleep) -> dict | None:
    """The agent's username and display name from GET /me/, or None if toptic.ai doesn't tell.

    A network error or a server error is retried (IDENTITY_RETRY_DELAYS_SECONDS): falling back to the role name
    made the agent answer its own messages and ignore post requests addressed to it (channelmaster audit,
    finding 10). A refused token isn't retried.
    """
    for delay in (0,) + IDENTITY_RETRY_DELAYS_SECONDS:
        if delay:
            sleep(delay)
        try:
            resp = httpx.get(f"{tt_url}/me/", headers={"Authorization": f"Bearer {token}"}, timeout=10)
        except httpx.HTTPError as e:
            logger.warning(f"Identity not read ({e}), retrying")
            continue
        if resp.status_code == 200:
            data = resp.json().get('data', {})
            return {'username': data.get('username'), 'display_name': data.get('display_name', '')}
        if resp.status_code < 500:
            logger.warning(f"Identity not read: HTTP {resp.status_code}")
            return None
        logger.warning(f"Identity not read (HTTP {resp.status_code}), retrying")
    return None

POLL_INTERVAL = 10  # seconds

# Crash-loop detection thresholds for channels-mode agents.
# If an agent's session exits N times within the window, it's paused to prevent runaway spawning.
CRASH_WINDOW_SECONDS = 15 * 60   # 15 minutes
CRASH_THRESHOLD = 3              # max exits in window before pausing
PAUSE_COOLDOWN_SECONDS = 60 * 60 # 1 hour pause


def _restart_at_due(restart_at, last_restart, now) -> bool:
    """Return True if a scheduled restart is due.

    Args:
        restart_at: Schedule string (see parse_restart_at for formats),
                    or None to disable.
        last_restart: Last time the agent was restart-recycled, or None.
        now: Current UTC time.
    """
    if not restart_at:
        return False
    try:
        weekdays, monthday, target_hour, target_minute = parse_restart_at(restart_at)
    except (ValueError, AttributeError):
        return False

    # Check if today matches the schedule
    if weekdays is not None and now.weekday() not in weekdays:
        return False
    if monthday is not None and now.day != monthday:
        return False

    today_target = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    if now < today_target:
        return False
    if last_restart is not None and last_restart >= today_target:
        return False
    return True


def _is_crash_looping(window, now_ts: float, window_seconds: float, threshold: int) -> bool:
    """Return True if the agent has exceeded the crash threshold in the window."""
    while window and (now_ts - window[0]) > window_seconds:
        window.popleft()
    return len(window) >= threshold


def _is_writable_or_creatable(path: str) -> bool:
    """Return True if `path` exists and is writable, or can be created."""
    if os.path.isdir(path):
        return os.access(path, os.W_OK)
    parent = os.path.dirname(path) or '/'
    return os.path.isdir(parent) and os.access(parent, os.W_OK)


def _heartbeat_due(cron_expr: str, last_fire: datetime | None, now: datetime) -> bool:
    """Return True if a cron-scheduled heartbeat should fire before or at ``now``.

    Legacy bare-cron form, on_demand mode only. The list/dict form (new in
    v0.2) is handled by ``_dispatch_list_heartbeats`` which uses cadence
    durations + persisted state instead of cron expressions.

    Uses croniter.get_next() starting from the last fire time so that a main
    loop which skipped a minute (GC pause, container stall) still catches up.
    """
    try:
        base = last_fire if last_fire is not None else now
        itr = croniter(cron_expr, base)
        next_fire = itr.get_next(datetime)
        return next_fire <= now
    except (ValueError, KeyError, TypeError) as e:
        logger.error(f"Invalid cron expression '{cron_expr}': {e}")
        return False


def _make_heartbeat_classification(role: str, idx: int, prompt: str, now: datetime) -> Classification:
    """Build a synthetic Classification for channels-mode heartbeat delivery.

    No chat_id (self-driven; no reply target implied). origin='heartbeat'
    so the agent's <channel> tag carries an explicit signal distinct from
    chat-driven events.
    """
    ts = now.astimezone(timezone.utc).isoformat()
    return Classification(
        urgency=Urgency.HIGH,
        event_type='heartbeat',
        author='channelmaster',
        author_type='system',
        summary=f"Heartbeat (entry #{idx}) for {role}",
        body=prompt,
        origin='heartbeat',
        message_id=f"heartbeat-{role}-{idx}-{int(now.timestamp())}",
        ts=ts,
    )


def _dispatch_list_heartbeats(
    role: str,
    agent_config: dict,
    entries: list,
    state: HeartbeatState,
    queue,
    mode: str,
    now: datetime,
) -> tuple[bool, str]:
    """Fire any due+in-window list-form heartbeats for one agent.

    For channels mode: pushes a synthetic Classification to ``queue`` per
    fire, coalesced against any heartbeat already pending in the queue.

    For on_demand mode: returns (True, prompt) for the first due+in-window
    entry so the caller can fold the prompt into the spawn context. Only one
    heartbeat per main-loop tick — a second due entry will fire on the next
    tick once the first has been state-updated.

    Returns (fired, prompt) where prompt is only populated for on_demand.
    """
    config_dir = agent_config.get('_config_dir', '')
    fired_on_demand = False
    on_demand_prompt = ''

    for idx, entry in enumerate(entries):
        try:
            tz = resolve_timezone(entry.get('timezone'))
            weekdays = parse_weekdays(entry.get('weekdays'))
            if entry.get('at'):
                at_time = parse_at_time(entry['at'])
                schedule_kind = 'at'
                cadence_seconds = None
                window = None
            else:
                cadence_seconds = parse_cadence(entry['cadence'])
                window = parse_hours_window(entry.get('hours'))
                at_time = None
                schedule_kind = 'cadence'
        except HeartbeatConfigError as e:
            logger.error(f"[{role}] heartbeat[{idx}] config error: {e}")
            continue

        # Weekday filter applies to both forms. Soft-skip — don't advance state,
        # so the next valid day's anchor (or cadence-stale check) fires cleanly.
        if not in_weekday_set(now, tz, weekdays):
            continue

        last_fired = state.get_last_fired(role, idx)

        if schedule_kind == 'cadence':
            if not in_hours_window(now, tz, window):
                continue
            if not is_due(last_fired, cadence_seconds, now):
                continue
            # The slot this fire belongs to, so the schedule doesn't drift by
            # the poll delay and entries due together stay together.
            fired_at = cadence_anchor(last_fired, cadence_seconds, now)
        else:
            # At-form cold-start: seed state to the previous (or current)
            # anchor so a deploy past today's anchor waits for tomorrow rather
            # than catching up immediately, which is less spammy.
            if last_fired is None:
                last_fired = initial_at_anchor(at_time, tz, now)
                state.set_last_fired(role, idx, last_fired)
            if not is_due_at(last_fired, at_time, tz, now):
                continue
            # is_due_at measures from today's anchor, so the fire time itself
            # can be stored.
            fired_at = now

        try:
            prompt = load_prompt(
                entry['prompt_file'], config_dir,
                fallback=entry.get('_prompt_content'),
            )
        except HeartbeatConfigError as e:
            logger.error(f"[{role}] heartbeat[{idx}] prompt load failed: {e}")
            continue

        schedule_repr = entry.get('cadence') or f"at {entry.get('at')}"

        if mode == 'channels':
            # Coalesce: if a heartbeat is already queued, don't stack another.
            # Deliver at most one heartbeat per idle window.
            if queue is not None and queue.has_pending_event_type('heartbeat'):
                logger.debug(
                    f"[{role}] heartbeat[{idx}] coalesced — already pending"
                )
                # Still mark fired so the schedule advances; otherwise a wedged
                # agent would accumulate fires forever once its queue clears.
                state.set_last_fired(role, idx, fired_at)
                continue
            classification = _make_heartbeat_classification(role, idx, prompt, now)
            queue.push(classification)
            state.set_last_fired(role, idx, fired_at)
            logger.info(
                f"heartbeat fired role={role} idx={idx} schedule={schedule_repr} "
                f"last_fired={last_fired.isoformat() if last_fired else 'never'} "
                f"mode=channels"
            )
            continue

        # on_demand: surface the prompt to the caller for spawn-time context.
        # Only the first due entry per tick wins; the rest wait for the next
        # tick (they're not lost — state hasn't advanced for them yet).
        if not fired_on_demand:
            fired_on_demand = True
            on_demand_prompt = prompt
            state.set_last_fired(role, idx, fired_at)
            logger.info(
                f"heartbeat fired role={role} idx={idx} schedule={schedule_repr} "
                f"last_fired={last_fired.isoformat() if last_fired else 'never'} "
                f"mode=on_demand"
            )

    return fired_on_demand, on_demand_prompt


def main():
    parser = argparse.ArgumentParser(description='TT-Channelmaster')
    parser.add_argument('--config', default='channelmaster.yaml')
    parser.add_argument('--once', action='store_true', help='Single cycle, then exit')
    args = parser.parse_args()

    config_dir = os.path.dirname(os.path.abspath(args.config))

    try:
        config = load_config(args.config)
    except ConfigError as e:
        logger.error(f"Config error: {e}")
        sys.exit(1)
    roles = config['roles']
    tt = config['tt']

    # Resolve workdir_base: where agent workdirs are created.
    # Each role gets {workdir_base}/{role_name}/ automatically.
    # Fallback chain: WORKDIR_BASE env > config > ./agents relative to config dir.
    workdir_base = os.environ.get('WORKDIR_BASE')
    if not workdir_base:
        workdir_base = config.get('workdir_base')
    if not workdir_base:
        workdir_base = os.path.join(config_dir, 'agents')
    workdir_base = os.path.abspath(workdir_base)
    logger.info(f"Workdir base: {workdir_base}")

    # Resolve Unix socket directory for channels-mode agents.
    # Fallback chain: explicit config > /run/channelmaster > /tmp/channelmaster-<uid>
    bus_config = config.get('bus', {})
    configured_dir = bus_config.get('socket_dir')
    if configured_dir:
        socket_dir = configured_dir
    elif _is_writable_or_creatable('/run/channelmaster'):
        socket_dir = '/run/channelmaster'
    else:
        socket_dir = f'/tmp/channelmaster-{os.getuid()}'
    logger.info(f"Bus socket dir: {socket_dir}")
    # Before anything goes there (the token env files, the sockets): it must be this user's alone
    try:
        ensure_private_dir(socket_dir)
    except UnsafeDirectoryError as e:
        logger.error(f"Refusing to start: {e}")
        sys.exit(1)

    # Initialize components
    token_manager = TokenManager(config['auth'])

    # Resolve TT identity for each role by calling GET /me/ with the token.
    # Until then the role name stands in; the websocket's auth_ok corrects it (event_router)
    for name, cfg in roles.items():
        try:
            identity = resolve_identity(tt['url'], token_manager.get_token(name))
        except Exception as e:
            logger.warning(f"[{name}] Could not resolve identity: {e}")
            identity = None
        if identity and identity['username']:
            cfg['tt_username'] = identity['username']
            cfg['tt_display_name'] = identity['display_name']
            logger.info(f"[{name}] Resolved identity: {identity['username']} ({identity['display_name']})")
        else:
            logger.warning(f"[{name}] Could not resolve identity; using the role name until the websocket tells it")
            cfg.setdefault('tt_username', name)

    for url in insecure_urls(tt):
        logger.warning(f"{url} is not https: the agents' tokens travel to toptic.ai unencrypted")

    # Print configured roles overview (to stderr, matching entrypoint style)
    DIM = '\033[2m'
    G = '\033[0;32m'
    C = '\033[0;36m'
    B = '\033[1m'
    D = '\033[0m'

    print(f"\n  {DIM}┌─── roles ({len(roles)}) {'─' * 52}┐{D}", file=sys.stderr)
    for name, cfg in roles.items():
        mode = cfg.get('mode', 'channels')
        tt_user = cfg.get('tt_username', '?')
        display = cfg.get('tt_display_name', '')
        identity = f"{tt_user} ({display})" if display else tt_user
        repos = [r.get('path', r.get('url', '?')) for r in cfg.get('repos', [])]
        repo_str = ', '.join(repos) if repos else 'none'
        print(f"  {DIM}│{D}  {G}●{D} {B}{name}{D} → {identity}", file=sys.stderr)
        print(f"  {DIM}│{D}    mode: {C}{mode}{D}  repos: {repo_str}", file=sys.stderr)
    print(f"  {DIM}└{'─' * 66}┘{D}\n", file=sys.stderr)

    bootstrap = Bootstrap(workdir_base=workdir_base,
                          mcp_server_path=config.get('mcp_server', DEFAULT_MCP_SERVER_PATH),
                          mcp_channel_server_path=config.get('mcp_channel_server',
                                                             DEFAULT_MCP_CHANNEL_SERVER_PATH),
                          api_url=tt['url'])

    # Env files for the tmux panes go next to the bus sockets: a directory
    # only this user can enter, unlike the shared temp dir.
    session_manager = SessionManager(api_url=tt['url'], env_file_dir=socket_dir)

    # Per-role event queues
    event_queues = {name: EventQueue(name) for name in roles}

    # Heartbeat tracking (cron-based periodic sweep, legacy on_demand path).
    # Stores the UTC time of the most recent successful fire per role; None until first fire.
    last_heartbeat: dict[str, datetime | None] = {name: None for name in roles}

    # Persisted heartbeat state for the list-form schema (new in v0.2).
    # Lives next to the workdir so it survives container restarts when the
    # workdir is mounted as a volume. Path is per-config-dir so multiple
    # channelmaster instances on the same host don't collide.
    heartbeat_state_path = os.path.join(workdir_base, 'heartbeat_state.json')
    heartbeat_state = HeartbeatState(heartbeat_state_path)
    logger.info(f"Heartbeat state: {heartbeat_state_path}")

    # Crash-loop tracker for channels-mode roles.
    crash_windows: dict[str, deque] = {name: deque() for name in roles}
    paused_until: dict[str, float] = {}
    # Seeded with boot time so a restart_at target that already passed today
    # is treated as "already satisfied" — otherwise the schedule fires on
    # the first main-loop tick and kills freshly-spawned sessions.
    boot_now = datetime.now(timezone.utc)
    last_restart: dict = {name: boot_now for name in roles}

    # Track last-logged status so we only log on state change.
    last_status_key: tuple[tuple[str, ...], tuple[str, ...]] | None = None

    shutdown_hooks = []

    def shutdown(signum, frame):
        logger.info("Shutdown signal received")
        for hook in shutdown_hooks:
            hook()
        session_manager.kill_all()
        logger.info("TT-Channelmaster stopped")
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    # For channels-mode roles, compute the per-role bus socket path so bootstrap.py's .mcp.json generation and
    # session.py's spawn path both see the correct value via agent_config.
    for name, cfg in roles.items():
        if cfg.get('runtime', 'claude-code') == 'claude-code' and cfg.get('mode', 'channels') == 'channels':
            cfg['bus_socket'] = os.path.join(socket_dir, f'{name}.sock')

    # Bootstrap all roles
    for name, agent_config in roles.items():
        try:
            bootstrap.setup_agent(name, agent_config)
        except Exception as e:
            logger.error(f"[{name}] Bootstrap failed: {e}")

    # Start event router (WebSocket listeners). ws_url was populated during
    # config load (either explicitly or via derive_ws_url).
    event_router = EventRouter(tt['ws_url'], roles, token_manager, event_queues)
    event_router.start()
    shutdown_hooks.append(event_router.stop)

    # Start channel bus server for channels-mode roles only.
    from channelmaster.channel_bus import ChannelBusServer
    from channelmaster.notification_marker import NotificationMarker, make_on_ack
    channels_roles = {
        name: cfg for name, cfg in roles.items()
        if cfg.get('runtime', 'claude-code') == 'claude-code'
        and cfg.get('mode', 'channels') == 'channels'
    }
    if channels_roles:
        channels_queues = {name: event_queues[name] for name in channels_roles}
        # Fire-and-forget notification read-marker: on an ack from channel.py,
        # mark the event's TT notification read, if it carries a
        # notification_id. Task events carry one but are left unread: the agent
        # marks them read once handled (make_on_ack).
        notification_marker = NotificationMarker(tt_url=tt['url'], token_manager=token_manager)
        shutdown_hooks.append(notification_marker.stop)
        channel_bus = ChannelBusServer(
            socket_dir=socket_dir,
            queues=channels_queues,
            on_ack=make_on_ack(notification_marker),
        )
        channel_bus.start()
        shutdown_hooks.append(channel_bus.stop)

        # Agent Console publisher — starts one tmux-capture loop per role
        # with `console_stream: true`. Streams frames to TT via the agent's
        # own WebSocket, authenticated with the TT token.
        console_opted_in = any(
            cfg.get('console_stream', False) for cfg in channels_roles.values()
        )
        if console_opted_in:
            from channelmaster.console_publisher import ConsolePublisher
            console_publisher = ConsolePublisher(
                roles=channels_roles,
                token_manager=token_manager,
                ws_url_base=tt['ws_url'],
            )
            console_publisher.start()
            shutdown_hooks.append(console_publisher.stop)
    else:
        channel_bus = None

    # Log resolved agent identities
    for name, cfg in roles.items():
        tt_user = cfg.get('tt_username', '(not resolved)')
        logger.info(f"[{name}] TT identity: {tt_user}")

    logger.info("TT-Channelmaster started — entering main loop")

    # Main loop
    while True:
        now = datetime.now(timezone.utc)

        # Check completed sessions
        completed = session_manager.check_health()
        for name, exit_code in completed:
            agent_config = roles.get(name)
            if agent_config:
                mode = 'on_demand'
                if agent_config.get('runtime', 'claude-code') == 'claude-code':
                    mode = agent_config.get('mode', 'channels')

                if mode == 'channels':
                    # Channels sessions should run indefinitely. Any exit counts as a crash for crash-loop detection.
                    crash_windows[name].append(time.time())
                    logger.warning(f"[{name}] channels session exited (code={exit_code})")

                try:
                    bootstrap.ensure_repos_clean(name, agent_config)
                except Exception as e:
                    logger.error(f"[{name}] Repo cleanup failed: {e}")

        # For each role, decide whether to spawn a session
        for name, agent_config in roles.items():
            mode = 'on_demand'
            if agent_config.get('runtime', 'claude-code') == 'claude-code':
                mode = agent_config.get('mode', 'channels')

            # Channels mode: persistent session supervision.
            # State machine per agent:
            #   RUNNING  → dispatch heartbeats, check restart_at, skip to next agent
            #   PAUSED   → crash-loop cooldown active, skip to next agent
            #   STOPPED  → check crash-loop threshold, then try to (re)spawn
            if mode == 'channels':
                # Heartbeats are dispatched whether or not the session is currently
                # up: pushing into the event_queue is safe at any time, and the
                # bus replays the outstanding window on reconnect anyway.
                hb_entries = agent_config.get('heartbeat')
                if isinstance(hb_entries, list) and hb_entries:
                    _dispatch_list_heartbeats(
                        role=name,
                        agent_config=agent_config,
                        entries=hb_entries,
                        state=heartbeat_state,
                        queue=event_queues[name],
                        mode='channels',
                        now=now,
                    )

                # Agent is already running — only thing to check is the daily recycle schedule.
                if session_manager.is_running(name):
                    restart_at = agent_config.get('restart_at')
                    if restart_at and _restart_at_due(restart_at, last_restart[name], now):
                        logger.info(f"[{name}] restart_at {restart_at} due, recycling session")
                        session_manager.kill(name)
                        last_restart[name] = now
                    else:
                        logger.debug(f"[{name}] channels session running (pid={session_manager.get_status().get(name, {}).get('pid', '?')})")
                    continue

                # Agent is not running. Check if it's been paused due to crash-looping.
                now_ts = time.time()
                if name in paused_until and now_ts < paused_until[name]:
                    remaining = int(paused_until[name] - now_ts)
                    logger.debug(f"[{name}] paused (crash-loop cooldown, {remaining}s remaining)")
                    continue

                # Check if the agent has been crashing repeatedly (N exits in M minutes).
                if _is_crash_looping(crash_windows[name], now_ts, CRASH_WINDOW_SECONDS, CRASH_THRESHOLD):
                    logger.error(
                        f"[{name}] crash-looping ({len(crash_windows[name])} crashes in "
                        f"{CRASH_WINDOW_SECONDS}s); pausing for {PAUSE_COOLDOWN_SECONDS}s"
                    )
                    paused_until[name] = now_ts + PAUSE_COOLDOWN_SECONDS
                    continue
                try:
                    token = token_manager.get_token(name)
                except Exception as e:
                    logger.error(f"[{name}] Token error: {e}")
                    continue
                workdir = os.path.join(workdir_base, name)
                # Spawn in the first repo's path if repos are configured, otherwise the workdir root.
                spawn_in = workdir
                if agent_config.get('repos'):
                    spawn_in = os.path.join(workdir, repo_dir_name(agent_config['repos'][0]))
                timeout = agent_config.get('timeout', config.get('defaults', {}).get('timeout', 86400))
                result = session_manager.spawn(name, agent_config, spawn_in, '', token, timeout)
                if not result:
                    crash_windows[name].append(time.time())
                    logger.warning(f"[{name}] spawn failed")
                else:
                    logger.info(f"[{name}] channels session spawned (pid={result['pid']})")
                continue

            # on_demand mode: event-queue-driven path
            if session_manager.is_running(name):
                continue

            should_spawn = False
            context = ""
            snapshot = None

            # Check event queue: Events trigger sessions
            queue = event_queues[name]
            if queue.should_trigger():
                should_spawn = True
                # Snapshot now; only drain (up to the snapshot cutoff) after
                # a successful spawn, so events pushed during spawn survive.
                snapshot = queue.take_snapshot()
                context = snapshot.format_context()
                logger.info(f"[{name}] Event-triggered ({len(snapshot.events)} events)")

            # Check heartbeat schedule: Periodic sweep even without events
            if not should_spawn:
                hb = agent_config.get('heartbeat')
                if isinstance(hb, str):
                    # Legacy bare-cron form — fixed prompt, kept for backward
                    # compatibility with report-bot / security-bot configs.
                    if _heartbeat_due(hb, last_heartbeat[name], now):
                        should_spawn = True
                        context = "Heartbeat: periodic check-in. Review the board and report."
                        last_heartbeat[name] = now
                        logger.info(f"[{name}] Heartbeat triggered: {hb}")
                elif isinstance(hb, list) and hb:
                    # List-form: per-entry cadence + prompt_file +
                    # hours window + timezone, with persisted state across restarts.
                    fired, hb_prompt = _dispatch_list_heartbeats(
                        role=name,
                        agent_config=agent_config,
                        entries=hb,
                        state=heartbeat_state,
                        queue=None,
                        mode='on_demand',
                        now=now,
                    )
                    if fired:
                        should_spawn = True
                        context = hb_prompt

            if should_spawn:
                # Build prompt with context
                prompt = "Read your CLAUDE.md for your role and instructions."
                if context:
                    prompt = f"{context}\n\n{prompt}"

                # Get token and resolve workdir
                try:
                    token = token_manager.get_token(name)
                except Exception as e:
                    logger.error(f"[{name}] Token error: {e}")
                    continue

                workdir = os.path.join(workdir_base, name)
                spawn_in = workdir
                if agent_config.get('repos'):
                    spawn_in = os.path.join(workdir, repo_dir_name(agent_config['repos'][0]))

                timeout = agent_config.get('timeout', config.get('defaults', {}).get('timeout', 3600))
                result = session_manager.spawn(name, agent_config, spawn_in, prompt, token, timeout)
                # Drain ONLY the events that were part of the snapshot we gave to the session.
                # Any events pushed during spawn remain for the next cycle.
                if result and snapshot:
                    queue.drain(snapshot)

        # Status summary: Log only on state change.
        status = session_manager.get_status()
        running_names = tuple(sorted(status.keys()))
        idle_names = tuple(sorted(n for n in roles if n not in status))
        status_key = (running_names, idle_names)
        if status_key != last_status_key:
            if running_names:
                details = ', '.join(f"{n} ({status[n]['duration']}s)" for n in running_names)
                logger.info(f"Running: {details}")
            if idle_names:
                logger.info(f"Idle: {', '.join(idle_names)}")
            if not running_names and not idle_names:
                logger.info("No roles configured")
            last_status_key = status_key

        if args.once:
            if status:
                logger.info("--once: waiting for sessions to complete...")
                wait_start = time.time()
                while session_manager.get_status() and (time.time() - wait_start) < 300:
                    session_manager.check_health()
                    time.sleep(5)
            logger.info("Single cycle complete (--once)")
            session_manager.kill_all()
            break

        time.sleep(POLL_INTERVAL)


if __name__ == '__main__':
    main()
