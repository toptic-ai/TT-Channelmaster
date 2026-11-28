"""Session management for TT-Channelmaster agents.

Spawns, monitors, and kills agent processes. Supports multiple runtimes:
- claude-code: spawns `claude` CLI with MCP tools + optional channels
- python: spawns the role's `command`

Agent output is prefixed with [agent_name] for log separation.
"""

import logging
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

from datetime import datetime

logger = logging.getLogger(__name__)


# Fixed virtual-terminal dimensions for headless channels-mode tmux panes.
# Large enough for code review without scrolling, small enough that
# capture-pane frames stay compact for the Agent Console stream.
TMUX_COLS = 120
TMUX_ROWS = 40

# Claude Code's startup prompts, recognised by their title in the pane and
# answered only while on screen. Bypass permissions focuses "No, exit", so
# it takes Down then Enter; bootstrap writes skipDangerousModePermissionPrompt,
# so it usually doesn't appear at all. Dev channels focuses "I am using this
# for local development", so it takes Enter. Blind keys on a timer sent the
# bypass Down to the dev-channels prompt, whose Enter then picked "Exit".
_BYPASS_PROMPT_TITLE = 'Claude Code running in Bypass Permissions mode'
_BYPASS_PROMPT_KEYS = ('Down', 'Enter')
_DEV_CHANNELS_PROMPT_TITLE = 'Loading development channels'
_DEV_CHANNELS_PROMPT_KEYS = ('Enter',)
# How long to wait for the dev-channels prompt, and how often to look.
_STARTUP_PROMPT_TIMEOUT = 60.0
_PROMPT_POLL_INTERVAL = 0.5


# Environment variables that are safe to forward to an agent subprocess.
# Anything not on this list is dropped: no TT_TOKEN_* of other agents, no
# OpenBao or other channelmaster setting. CLAUDE_CONFIG_DIR is intentionally
# NOT in this list — it's set per-agent by `claude_config_dir_for()` so each
# agent has its own credentials + session state.
_BASE_ENV_PASSTHROUGH = (
    'PATH', 'HOME', 'USER', 'LANG', 'TERM', 'LC_ALL', 'TZ', 'SHELL',
    'XDG_RUNTIME_DIR', 'SSH_AUTH_SOCK',
)
# How Claude Code authenticates and which provider it talks to: an API key
# or OAuth token, a gateway, or Amazon Bedrock / Google Vertex AI with the
# cloud credentials they read.
_CLAUDE_PROVIDER_PASSTHROUGH = (
    'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_BASE_URL',
    'CLAUDE_CODE_USE_BEDROCK', 'ANTHROPIC_BEDROCK_BASE_URL', 'CLAUDE_CODE_SKIP_BEDROCK_AUTH',
    'AWS_REGION', 'AWS_DEFAULT_REGION', 'AWS_PROFILE', 'AWS_ACCESS_KEY_ID',
    'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN', 'AWS_BEARER_TOKEN_BEDROCK',
    'CLAUDE_CODE_USE_VERTEX', 'ANTHROPIC_VERTEX_BASE_URL', 'ANTHROPIC_VERTEX_PROJECT_ID',
    'CLOUD_ML_REGION', 'GOOGLE_APPLICATION_CREDENTIALS', 'GOOGLE_CLOUD_PROJECT',
)
# Outbound network setup: proxies (both spellings are in use) and extra CAs.
_NETWORK_PASSTHROUGH = (
    'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY', 'https_proxy', 'http_proxy', 'no_proxy',
    'NODE_EXTRA_CA_CERTS',
)
_SAFE_ENV_PASSTHROUGH = _BASE_ENV_PASSTHROUGH + _CLAUDE_PROVIDER_PASSTHROUGH + _NETWORK_PASSTHROUGH


# Variables tmux itself sets in a pane. The channels-mode launcher keeps
# them; every other variable comes from the agent's env file.
_TMUX_PANE_VARS = ('TERM', 'TMUX', 'TMUX_PANE')
_ENV_FILE_PREFIX = 'channelmaster-env-'
_PRIVATE_DIR_MODE = 0o700


def ensure_private_dir(directory: str) -> None:
    """Create `directory` if needed and restrict it to its owner."""
    os.makedirs(directory, mode=_PRIVATE_DIR_MODE, exist_ok=True)
    try:
        os.chmod(directory, _PRIVATE_DIR_MODE)
    except OSError as e:
        # A configured directory owned by someone else; the env files
        # themselves are still mode 0600.
        logger.warning(f"Could not restrict {directory} to its owner: {e}")


def remove_leftover_env_files(directory: str) -> None:
    """Delete env files a pane launcher never consumed (e.g. after a crash)."""
    for name in os.listdir(directory):
        if name.startswith(_ENV_FILE_PREFIX):
            os.remove(os.path.join(directory, name))
            logger.warning(f"Removed leftover env file {name} from {directory}")


def write_env_file(env: dict, directory: str | None = None) -> str:
    """Write `env` to a new mode-0600 file as sh assignments; return its path.

    Secrets reach a tmux pane through this file instead of tmux's argv,
    which any process on the host can read. `directory` should be private
    to the user (the bus socket directory); None uses the system temp dir.
    """
    fd, path = tempfile.mkstemp(prefix=_ENV_FILE_PREFIX, dir=directory)
    with os.fdopen(fd, 'w') as f:
        for key, value in env.items():
            if key not in _TMUX_PANE_VARS:
                f.write(f'{key}={shlex.quote(value)}\n')
    return path


def env_file_launcher(env_file: str, command: str) -> str:
    """The tmux pane command that runs `command` with only the env file's vars.

    `env -i` drops the environment a tmux pane inherits from the tmux server,
    i.e. channelmaster's own, which holds every agent's TT_TOKEN_*. The env
    file is removed before `command` starts.
    """
    keep = ' '.join(f'{var}="${var}"' for var in _TMUX_PANE_VARS)
    script = f'set -a; . "$0"; set +a; rm -f -- "$0"; exec {command}'
    return f'exec env -i {keep} /bin/sh -c {shlex.quote(script)} {shlex.quote(env_file)}'


def claude_config_dir_for(agent_name: str) -> str:
    """Where an agent's Claude Code config + credentials live.

    Each agent gets its own directory under the shared claude-config PVC
    so N channels-mode agents can authenticate independently. The TUI
    stores `.credentials.json`, `settings.json`, `sessions/`, `projects/`
    under `$CLAUDE_CONFIG_DIR` — with a shared default, 4 concurrent
    claudes fight over the same files (one can auth, the rest see OAuth
    screens forever).
    """
    home = os.environ.get('HOME', '/home/claude')
    return os.path.join(home, '.claude', 'agents', agent_name)


def _base_env():
    # With gosu in the entrypoint, HOME and USER are already correct
    # (/home/claude and claude). We just forward them along with
    # the safe passthrough vars.
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/usr/local/bin'),
        'HOME': os.environ.get('HOME', '/home/claude'),
        'USER': os.environ.get('USER', 'claude'),
        'LANG': os.environ.get('LANG', 'C.UTF-8'),
        'TERM': os.environ.get('TERM', 'xterm'),
    }
    for key in _SAFE_ENV_PASSTHROUGH:
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def build_claude_env(agent_name: str, token: str) -> dict:
    """Build the environment for a Claude Code subprocess.

    Only whitelisted vars are forwarded. The agent's TT token is injected
    as TOPTIC_TOKEN and nothing else TT-related leaks in.
    """
    env = _base_env()
    env['TOPTIC_TOKEN'] = token
    env['CLAUDE_CONFIG_DIR'] = claude_config_dir_for(agent_name)
    return {k: v for k, v in env.items() if v}


def build_channels_env(agent_name: str, token: str, bus_socket: str) -> dict:
    """Build the environment for a channels-mode Claude Code subprocess.

    Like build_claude_env but also injects AGENT_NAME and
    CHANNELMASTER_BUS_SOCKET, which toptic_mcp/channel.py reads on
    startup to dial its per-agent bus socket.

    Uses the same safe-var allowlist as Claude sessions so other
    agents' TT_TOKEN_* vars cannot leak into the child process.
    """
    env = _base_env()
    env['TOPTIC_TOKEN'] = token
    env['AGENT_NAME'] = agent_name
    env['CHANNELMASTER_BUS_SOCKET'] = bus_socket
    env['CLAUDE_CONFIG_DIR'] = claude_config_dir_for(agent_name)
    return {k: v for k, v in env.items() if v}


def build_python_env(agent_name: str, token: str, api_url: str) -> dict:
    """Build the environment for a Python runtime subprocess.

    Uses the same whitelist as Claude sessions so a python agent cannot
    see other agents' TT_TOKEN_* variables.
    """
    env = _base_env()
    env['TOPTIC_TOKEN'] = token
    env['TOPTIC_API_URL'] = api_url
    return {k: v for k, v in env.items() if v}


def _remove_env_file(agent_name: str, env_file: str) -> None:
    """Remove an env file the pane launcher didn't consume."""
    try:
        os.remove(env_file)
    except FileNotFoundError:
        return
    logger.warning(f"[{agent_name}] pane launcher did not start; removed its env file")


def _confirm_startup_prompts(agent_name: str, session_name: str) -> bool:
    """Answer Claude Code's startup prompts by what the pane shows.

    Returns True once the dev-channels prompt was confirmed, False if it
    didn't show up within _STARTUP_PROMPT_TIMEOUT.
    """
    bypass_confirmed = False
    deadline = time.monotonic() + _STARTUP_PROMPT_TIMEOUT
    while time.monotonic() < deadline:
        screen = subprocess.run(['tmux', 'capture-pane', '-t', session_name, '-p'],
                                capture_output=True, text=True).stdout or ''
        if _DEV_CHANNELS_PROMPT_TITLE in screen:
            subprocess.run(['tmux', 'send-keys', '-t', session_name, *_DEV_CHANNELS_PROMPT_KEYS],
                           capture_output=True, text=True)
            logger.info(f"[{agent_name}] Confirmed dev channels prompt")
            return True
        # Still on screen for a moment after its keys were sent, so answer once.
        if not bypass_confirmed and _BYPASS_PROMPT_TITLE in screen:
            subprocess.run(['tmux', 'send-keys', '-t', session_name, *_BYPASS_PROMPT_KEYS],
                           capture_output=True, text=True)
            logger.info(f"[{agent_name}] Confirmed bypass permissions prompt")
            bypass_confirmed = True
        time.sleep(_PROMPT_POLL_INTERVAL)
    logger.warning(f"[{agent_name}] Dev channels prompt not seen within "
                   f"{_STARTUP_PROMPT_TIMEOUT:.0f}s; sent no confirmation")
    return False


class _TmuxSessionProxy:
    """Mimics subprocess.Popen interface for tmux-managed sessions.

    SessionManager expects proc.poll(), proc.pid, and proc.wait().
    This proxy checks tmux session existence instead of a direct PID.
    """

    def __init__(self, session_name: str, pane_pid: int):
        self.session_name = session_name
        self.pid = pane_pid
        self._returncode = None

    def poll(self):
        if self._returncode is not None:
            return self._returncode
        # Session gone → process ended.
        result = subprocess.run(['tmux', 'has-session', '-t', self.session_name],
                                capture_output=True, text=True)
        if result.returncode != 0:
            self._returncode = 0
            return 0
        # Session still exists but `remain-on-exit on` may be holding a
        # dead pane open for post-mortem. Detect that via #{pane_dead}.
        dead = subprocess.run(
            ['tmux', 'display-message', '-t', self.session_name,
             '-p', '#{pane_dead}'],
            capture_output=True, text=True)
        if dead.stdout.strip() == '1':
            self._returncode = 0
            return 0
        return None

    def wait(self, timeout=None):
        import time as _time
        start = _time.time()
        while True:
            if self.poll() is not None:
                return self._returncode
            if timeout and (_time.time() - start) > timeout:
                raise subprocess.TimeoutExpired(cmd='tmux', timeout=timeout)
            _time.sleep(1)

    def kill(self):
        subprocess.run(['tmux', 'kill-session', '-t', self.session_name],
                       capture_output=True, text=True)
        self._returncode = -9


class SessionManager:
    """Manages agent sessions across runtimes."""

    def __init__(self, api_url: str = '', env_file_dir: str | None = None):
        """
        Args:
            api_url: TT API URL handed to python runtimes.
            env_file_dir: Private directory for the env files of channels-mode
                tmux panes (channelmaster passes the bus socket directory).
                Leftovers from an earlier run are removed here.
        """
        self.sessions = {}  # agent_name -> session_info
        self.env_file_dir = env_file_dir
        if env_file_dir:
            ensure_private_dir(env_file_dir)
            remove_leftover_env_files(env_file_dir)
        # RLock because the SIGINT/SIGTERM handler runs on the main thread
        # and calls kill_all() → kill(); if the main loop was mid-check_health
        # or mid-get_status when the signal fired, re-acquiring a plain Lock
        # would deadlock.
        self._lock = threading.RLock()
        self.api_url = api_url

    def spawn(self, agent_name, agent_config, workdir, prompt, token, timeout=3600):
        """Spawn a session for an agent based on its runtime.

        Args:
            agent_name: agent identifier
            agent_config: full agent config dict
            workdir: working directory for the process
            prompt: the prompt/context to give the agent
            token: TT API token (passed via env, never written to disk)
            timeout: max session duration in seconds
        """
        if self.is_running(agent_name):
            logger.warning(f"[{agent_name}] Already running, skipping")
            return None

        runtime = agent_config.get('runtime', 'claude-code')

        if runtime == 'claude-code':
            mode = agent_config.get('mode', 'channels')
            if mode == 'channels':
                bus_socket = agent_config.get('bus_socket', '')
                # Channels sessions are persistent — no timeout. Lifecycle is
                # managed by restart_at (scheduled restarts) in the main loop.
                return self._spawn_claude_channels(agent_name, workdir, token, 0, bus_socket)
            return self._spawn_claude_on_demand(agent_name, workdir, prompt, token, timeout)
        elif runtime == 'python':
            return self._spawn_python(agent_name, agent_config, workdir, token, timeout)
        else:
            logger.error(f"[{agent_name}] Unknown runtime: {runtime}")
            return None

    def _spawn_claude_on_demand(self, agent_name, workdir, prompt, token, timeout):
        """Spawn a one-shot Claude Code session (on_demand mode).

        Uses claude's --print flag: process the prompt and exit.
        """
        cmd = ['claude', '-p', prompt, '--print', '--dangerously-skip-permissions']
        env = build_claude_env(agent_name, token)
        return self._spawn_process(agent_name, cmd, workdir, env, timeout)

    def _spawn_claude_channels(self, agent_name, workdir, token, timeout, bus_socket):
        """Spawn a persistent Claude Code session in channels mode.

        Uses tmux to provide a real virtual terminal — Claude Code requires
        a full TTY for its TUI to initialize and spawn MCP servers.

        Env is handed over in a mode-0600 env file (see env_file_launcher),
        so the token is in neither tmux's argv, a shell's stdin, a scrollback
        buffer, nor the console-publisher capture stream, and the pane gets
        only the allowlisted variables. Claude Code is exec'd as the pane's
        command and its two startup prompts (bypass permissions, dev
        channels) are answered via `tmux send-keys` once they show on screen.
        """
        session_name = f'cm-{agent_name}'

        env = build_channels_env(
            agent_name=agent_name,
            token=token,
            bus_socket=bus_socket
        )

        # Kill any stale tmux session from a previous run.
        subprocess.run(['tmux', 'kill-session', '-t', session_name],
                       capture_output=True, text=True)

        claude_cmd = (
            'claude '
            '--dangerously-load-development-channels server:toptic-channel '
            '--dangerously-skip-permissions'
        )

        env_file = write_env_file(env, self.env_file_dir)
        new_session_args = [
            'tmux', 'new-session', '-d', '-s', session_name, '-c', workdir,
            '-x', str(TMUX_COLS), '-y', str(TMUX_ROWS),
            env_file_launcher(env_file, claude_cmd),
        ]

        result = subprocess.run(new_session_args, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error(f"[{agent_name}] tmux new-session failed: {result.stderr}")
            _remove_env_file(agent_name, env_file)
            return None

        # Wipe the scrollback buffer as a defence in depth in case anything
        # rendered into the pane before claude fully took over.
        subprocess.run(['tmux', 'clear-history', '-t', session_name],
                       capture_output=True, text=True)

        # Keep the dead pane visible so `ttcm attach` can show what the
        # agent had on screen just before it exited.
        # _TmuxSessionProxy.poll() treats "pane dead but session alive"
        # as exit=0, so supervision still detects the exit and respawns.
        subprocess.run(['tmux', 'set-option', '-t', session_name,
                        'remain-on-exit', 'on'],
                       capture_output=True, text=True)

        logger.info(f"[{agent_name}] tmux session '{session_name}' created")

        _confirm_startup_prompts(agent_name, session_name)
        # The launcher removed it when it started; still there means it
        # never ran.
        _remove_env_file(agent_name, env_file)

        # Find the pane PID for monitoring.
        pane_pid_result = subprocess.run(
            ['tmux', 'display-message', '-t', session_name, '-p', '#{pane_pid}'],
            capture_output=True, text=True)
        tmux_pid = int(pane_pid_result.stdout.strip()) if pane_pid_result.stdout.strip().isdigit() else 0

        session = {
            'proc': _TmuxSessionProxy(session_name, tmux_pid),
            'started_at': datetime.now(),
            'pid': tmux_pid,
        }

        # Channels-mode sessions are persistent — skip the timeout watchdog.
        # Lifecycle is managed by restart_at (scheduled restarts) instead.
        if timeout and timeout > 0:
            timeout_thread = threading.Thread(target=self._timeout_watchdog,
                                              args=(agent_name, session['proc'], timeout),
                                              daemon=True)
            timeout_thread.start()

        with self._lock:
            self.sessions[agent_name] = session

        logger.info(f"[{agent_name}] Spawned in tmux (session={session_name}, pane_pid={tmux_pid})")
        return session

    def _spawn_python(self, agent_name, agent_config, workdir, token, timeout):
        """Spawn a Python agent script."""
        command = agent_config.get('command')
        if not command:
            logger.error(f"[{agent_name}] Python runtime requires 'command' in config")
            return None

        env = build_python_env(agent_name=agent_name,
                               token=token,
                               api_url=self.api_url)

        cmd = command.split() if isinstance(command, str) else command
        return self._spawn_process(agent_name, cmd, workdir, env, timeout)

    def _spawn_process(self, agent_name, cmd, workdir, env, timeout):
        """Spawn a process with output prefixing and timeout."""
        logger.info(f"[{agent_name}] Spawning: {' '.join(cmd[:3])}...")
        logger.info(f"[{agent_name}] Timeout: {timeout}s")

        try:
            proc = subprocess.Popen(cmd,
                                    cwd=workdir,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT,
                                    text=True,
                                    env=env,
                                    preexec_fn=os.setsid)
        except FileNotFoundError:
            logger.error(
                f"[{agent_name}] Command not found: {cmd[0]} "
                f"(cwd={workdir})"
            )
            return None
        except Exception as e:
            logger.error(
                f"[{agent_name}] Spawn failed: {e} "
                f"(cmd={' '.join(cmd)}, cwd={workdir})"
            )
            return None

        session = {
            'proc': proc,
            'started_at': datetime.now(),
            'pid': proc.pid,
        }

        # Log prefixer thread — reads stdout and prints with [agent_name] prefix
        log_thread = threading.Thread(target=self._log_prefixer,
                                      args=(agent_name, proc),
                                      daemon=True)
        log_thread.start()

        # Timeout watchdog
        timeout_thread = threading.Thread(target=self._timeout_watchdog,
                                          args=(agent_name, proc, timeout),
                                          daemon=True)
        timeout_thread.start()

        with self._lock:
            self.sessions[agent_name] = session

        logger.info(f"[{agent_name}] Spawned PID {proc.pid}")
        return session

    def _log_prefixer(self, agent_name, proc):
        """Read process stdout and print with [agent_name] prefix."""
        prefix = f"[{agent_name}]"
        try:
            for line in proc.stdout:
                line = line.rstrip('\n')
                if line:
                    print(f"{prefix} {line}", file=sys.stderr, flush=True)
        except (ValueError, OSError):
            pass  # pipe closed

    def _timeout_watchdog(self, agent_name, proc, timeout):
        """Kill process if it exceeds timeout."""
        start = time.time()
        while proc.poll() is None:
            if time.time() - start > timeout:
                logger.warning(f"[{agent_name}] Timeout ({timeout}s), killing")
                self.kill(agent_name)
                return
            time.sleep(5)

    def is_running(self, agent_name):
        with self._lock:
            session = self.sessions.get(agent_name)
            if not session:
                return False
            return session['proc'].poll() is None

    def check_health(self):
        """Find completed sessions. Returns list of (agent_name, exit_code)."""
        completed = []
        with self._lock:
            for name in list(self.sessions):
                proc = self.sessions[name]['proc']
                code = proc.poll()
                if code is not None:
                    started = self.sessions[name]['started_at']
                    duration = (datetime.now() - started).total_seconds()
                    status = 'completed' if code == 0 else 'failed'
                    logger.info(f"[{name}] Session {status} (exit={code}, duration={duration:.0f}s)")
                    completed.append((name, code))
                    del self.sessions[name]
        return completed

    def kill(self, agent_name):
        """Kill an agent session."""
        with self._lock:
            session = self.sessions.pop(agent_name, None)
        if not session:
            return
        proc = session['proc']
        if proc.poll() is None:
            logger.info(f"[{agent_name}] Killing (pid={proc.pid})")
            if isinstance(proc, _TmuxSessionProxy):
                proc.kill()
            else:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except (ProcessLookupError, ChildProcessError):
                        pass
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        logger.warning(f"[{agent_name}] Process still alive after SIGKILL")
                except (ProcessLookupError, ChildProcessError):
                    pass

    def kill_all(self):
        with self._lock:
            names = list(self.sessions)
        for name in names:
            self.kill(name)

    def get_status(self):
        """Return status dict for all sessions."""
        with self._lock:
            result = {}
            for name, info in self.sessions.items():
                proc = info['proc']
                duration = (datetime.now() - info['started_at']).total_seconds()
                result[name] = {
                    'status': 'running' if proc.poll() is None else 'ended',
                    'pid': info['pid'],
                    'duration': round(duration),
                }
        return result
