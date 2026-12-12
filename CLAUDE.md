# TT-Channelmaster

AI agent orchestrator for toptic.ai (TT). Manages Claude Code agent sessions,
routes real-time WebSocket events from TT, and handles agent lifecycles.

## Architecture

Two session modes: `channels` (persistent, real-time events via MCP channel
notifications) and `on_demand` (one-shot per event burst via claude --print).

```
channelmaster/              core orchestrator
  main.py                   entry point, main loop, session supervision
  config.py                 YAML config loading, validation, role_file resolution
  config_paths.py           which relative paths name config-folder files (shared by config + bundle)
  extension_bundle.py       deploy time: checks and packs the roles' skills/plugins/MCP scripts for k3s
  bootstrap.py              workspace provisioning: .mcp.json, CLAUDE.md generation
  session.py                process spawning (channels + on_demand), env building
  event_router.py           WebSocket listener per role, event classification
  event_queue.py            per-role queue with debounce + Condition-based blocking
  channel_bus.py            Unix socket bus server, outstanding window, ack protocol
  notification_marker.py    fire-and-forget TT notification read-marker (via on_ack)
  console_publisher.py      tmux capture → WebSocket stream for the Agent Console
  heartbeat.py              heartbeat schedules (cadence / at / cron) + persisted last-fired state
  auth.py                   token management (OpenBao / local / env), thread-safe cache
  bao_client.py             OpenBao token storage via kubectl exec (ttcm token set)
  user_store.py             ~/.config/ttcm/tokens.yaml: developer-side token cache

bin/ttcm                    CLI wrapper: deploy / observe / stop / token management

toptic_mcp/                 MCP servers (spawned by Claude Code, not by channelmaster)
  server.py                 TT REST API as MCP tools (FastMCP)
  client.py                 httpx REST client with Bearer auth + binary download
  channel.py                push-only channel server + per-event tool hints (low-level MCP Server)

BRANDING                    ASCII logo + metadata rendered in deploy scripts & container startup
VERSION                     current channelmaster version (read by deploy + entrypoint)
```

## Key concepts

**Roles, not agents.** The config defines roles (manager, developer, reviewer, tester).
Agent identity (tt_username) is resolved at runtime from the API token via GET /me/.
The TT URL itself is not stored in configs — it's prompted for at deploy time (default
`https://toptic.ai`) and injected into the resolved config.

**Two MCP servers per session.** `toptic` exposes the TT REST API as tools for reading and
writing TT data; only add tools for routes the toptic.ai API really has.
`toptic-channel` receives events from channelmaster's bus and pushes them into the session
as `notifications/claude/channel`. These are separate processes spawned by Claude Code
from `.mcp.json` — channelmaster doesn't speak MCP directly.

**Event pipeline.** TT WebSocket → EventRouter (classify, filter by wake_on) → EventQueue
(buffer, debounce for on_demand / immediate for channels) → ChannelBusServer (Unix socket
per role) → channel.py → MCP notification → Claude Code session.

**Tool hints per event.** `channel.py` appends a short hint block to every notification
listing the relevant `toptic` MCP tools (with IDs pre-filled) for replying or fetching
more context. The hint is descriptive, not prescriptive — the agent decides whether/how
to act. Hint templates live in one place (`build_hint()` in channel.py) so tool-signature
changes propagate in a single edit.

**At-least-once delivery + auto mark-read.** The bus uses a lightweight ack protocol:
channelmaster tracks an outstanding window of sent-but-unacked events. channel.py sends
an ack after a successful MCP push. Unacked events replay on reconnect. On each ack,
`NotificationMarker` (via the `on_ack` callback) marks the event's TT notification read.
That only happens for events that carry a `notification_id`, and toptic.ai's event stream
doesn't send notification or task events yet (only chat messages and topic posts), so for
now agents mark what they handled themselves and pick up task handoffs by heartbeat.

**Profile-scoped deployments.** Each deployment is keyed by a **profile** (defaults to
the config folder basename; override via `--profile` or top-level `profile:` in yaml).
Profiles namespace everything across backends:

- Docker: `COMPOSE_PROJECT_NAME=ttcm-<profile>` — separate volumes, networks, containers.
- K8s: shared `channelmaster` namespace, per-profile `namePrefix` (e.g.
  `dev-team-channelmaster`) + `app.kubernetes.io/instance=<profile>` label.
- OpenBao: paths under `secret/channelmaster/<profile>/` with a per-profile k8s-auth role.

The user token store at `~/.config/ttcm/tokens.yaml` is keyed by `<profile>.<role>` so
the same role name in two configs doesn't collide.

**Attached project folders.** Per-role `project_dir:` (docker only) + `--mount` on
`ttcm docker` bind-mounts a host folder at the same path inside the container. Bootstrap
skips repo clone + cleanup for that role and appends an "Attached Project" block to
CLAUDE.md so the agent knows where its project lives. Channelmaster never manages or
syncs the attached folder.

**Per-role extensions reach the agent on both backends.** A role's `skills`, `plugins`
and `mcp_servers` scripts live in its config folder. Docker bind-mounts that folder;
the k3s deploy packs the referenced files with `extension_bundle.py` into a per-profile
ConfigMap that `docker/extensions.sh` unpacks in the pod. Both deploys check the paths
first, by the rules in `config_paths.py`, which the config loader also uses to make
relative MCP script paths absolute.

## Config

Config defines roles in `channelmaster.yaml` with role descriptions in separate `.md` files.
Each deployment is a self-contained folder under `configs/`.

```
configs/
  development-team/     full team: manager + developer + reviewer + tester
  solo-developer/       single developer with a repo
  minimal/              single-role starting point
  research-bot/         always-on Q&A assistant
  report-bot/           scheduled reporter (on_demand mode)
  security-bot/         weekly security audit (on_demand mode)
  extensions-example/   one role with an MCP server, a skill and a plugin
  your-deployment/      custom configs (gitignored)
    channelmaster.yaml
    roles/*.md
    shared/*.md         files included via include_files
```

See `configs/README.md` for the full field reference and wake_on triggers.
`tests/test_example_configs.py` loads every template with the real loader, so
keep the templates and both READMEs in step when you add or rename one.

## Running tests

```bash
python -m pytest tests/ -v
```

Tests cover: event classification (including chat_kind / notification_id extraction),
queue drain/debounce, channel bus ack protocol (including seq-collision on reconnect),
socket safety, notification-marker fire-and-forget behavior, per-event hint generation
with prompt-injection sanitization, console publisher idle-pause, config validation,
bootstrap generation, session env isolation, heartbeat scheduling, MCP tool payloads
against the toptic.ai API contract, and that the example configs load. No tests require
a running TT instance or Claude Code session.

## Code style

- Aligned-paren kwargs, no trailing commas
- Plain section comments (`# Section`), not decorative banners
- ~100-120 char lines, don't aggressively wrap to 79
- Explicit if/else over ternary for readability
- Comments explain WHY, not WHAT
- Blank line between stdlib and third-party imports

## Git

- `main` holds the last released state.
- `release/v0.<minor>` (e.g. `release/v0.2`) collects the work for the next version.
  It branches from `main` and goes to `main` when that version is released.
- Work happens on short-lived branches from the release branch they target:
  `feature/<description>` or `fix/<description>`; branches made by an agent are
  `feature/<agent-name>/<description>`.
- Only the owner merges, always with `--no-ff`, so each branch stays visible in the
  history. Agents never merge.
- Commit messages use conventional prefixes (`feat:`, `fix:`, `test:`, `refactor:`,
  `docs:`) and say why.
- Never commit secrets, agent workdirs, or deployment-specific configs
- Never commit personal notes or status logs — legitimate project docs are fine
