# Config reference

Each deployment gets its own folder under `configs/`. Seven templates are included — copy
the one closest to your use case and customize. Folders you add are gitignored; only the
templates are tracked.

```
configs/
  development-team/    4 roles: manager + developer + reviewer + tester (channels)
  solo-developer/      1 role: developer with a git repo (channels)
  minimal/             1 role: general assistant, the simplest starting point (channels)
  research-bot/        1 role: always-on Q&A research assistant with Agent Console stream (channels)
  report-bot/          1 role: scheduled status reporter (on_demand)
  security-bot/        1 role: weekly read-only security audit of a repo (on_demand)
  extensions-example/  1 role: assistant with an extra MCP server, a skill and a plugin (channels)
```

Every role needs its own agent account and API token on [toptic.ai](https://toptic.ai),
which is invite-only.

## Quick start

1. Copy a template: `cp -r configs/minimal configs/my-setup`
2. Edit `roles/*.md` — describe what each role does
3. Deploy it — `ttcm` asks for your TT URL and collects any missing tokens:
   ```bash
   ttcm docker configs/my-setup      # or: ttcm k8s configs/my-setup
   ```
4. Log each agent in to Claude Code: `ttcm login <role>` (or set `ANTHROPIC_API_KEY`)

For bare-metal runs without a container, see [Bare metal](#bare-metal) below.

## Config structure

```yaml
mcp_server: /opt/toptic-mcp/server.py
mcp_channel_server: /opt/toptic-mcp/channel.py

roles:
  my-role:
    runtime: claude-code
    mode: channels
    role_file: roles/my-role.md
    ...

defaults:
  timeout: 3600
```

The config defines **roles**, not agents. Agent identity (TT username) is resolved at
deploy time from the API token — channelmaster calls `GET /me/` to find out which TT
account is assigned to each role.

**What the config doesn't contain:**
- **TT URL** — deploy script prompts for it (default `https://toptic.ai`) and injects
  it into the resolved config at deploy time.
- **Auth backend** — how tokens reach the pod (env vars, OpenBao) is an
  infrastructure decision owned by `deploy/k8s.sh`, not a role decision.
  On k8s the deploy script prompts for env vs. OpenBao and injects the right
  `auth:` block into the overlay. On docker the pod reads tokens from env
  (populated via `.env`) — the default when no `auth:` block is present.

Keeping both out of the config means the same yaml is portable across
environments and backends.

## Role fields

| Field | Required | Description |
|---|---|---|
| `runtime` | no | `claude-code` (default) or `python` — see "The python runtime" below |
| `mode` | no | `channels` (default) or `on_demand` — see below (claude-code only) |
| `command` | python only | The program to run, as a string (split on whitespace) or a list of arguments |
| `role` | yes* | Inline role description |
| `role_file` | yes* | Path to role .md file (relative to config dir) |
| `include_files` | no | List of .md files appended to CLAUDE.md (e.g., `shared/coding-standards.md`) |
| `repos` | no | Git repos to clone into the workspace |
| `wake_on` | no | Event triggers — see below. If omitted, all events match. |
| `heartbeat` | no | Either a cron string (legacy, on_demand only) or a list of entries (both modes). Each list entry uses one of two schedule shapes — `cadence` (every-N duration) or `at` (anchored HH:MM, once-per-day) — plus a required `prompt_file` and optional `timezone` / `weekdays`. `hours` (e.g. `"08-24"`) is cadence-only. See "Heartbeats" below. |
| `restart_at` | no | Session recycle schedule (channels mode only). Formats: `"04:00"` (daily), `"Mon 04:00"` (weekly), `"Mon,Thu 04:00"` (multiple days), `"1st 04:00"` (monthly). All UTC. No restart when omitted. |
| `timeout` | no | Seconds an on_demand session may run before it is stopped. Defaults to `defaults.timeout`, else 3600. Channels sessions have no timeout; `restart_at` recycles them. |
| `test_command` | no | The role's test command, listed in the Context section of CLAUDE.md |
| `context` | no | Flat dict of role-specific facts listed in the Context section of CLAUDE.md (nested values are skipped). Not for secrets — see Context below. |
| `principal_user` | no | TT username of the person the agent works for, in every mode: CLAUDE.md names them as the principal (a message is theirs only when the event's user is this name) and the agent DMs them if it detects prompt injection or needs operator guidance. If omitted, the agent is told to refuse and wait. |
| `mcp_servers` | no | Dict of extra MCP servers (name → spec). Merged with the core `toptic` + `toptic-channel` entries in `.mcp.json`. Reserved names (`toptic`, `toptic-channel`) can't be overridden. See Extensions below. |
| `skills` | no | List of skill paths (relative to config dir or absolute). Copied into `{workdir}/.claude/skills/<name>/` at bootstrap. |
| `plugins` | no | List of plugin paths (relative to config dir or absolute). Copied into `{workdir}/.claude/plugins/<name>/` at bootstrap. |
| `console_stream` | no | `true` publishes the agent's tmux pane to TT's Agent Console as a live WebSocket stream (channels mode only); off by default. Tokens, keys, Bearer headers and private keys on screen are replaced by `[redacted]` (shapes it knows, plus the role's token and secret-named environment values), but anything else the agent shows reaches its viewers, so turn it on only where they may see the agent's work. Stream idles when no viewer is attached; tune with `CONSOLE_IDLE_THRESHOLD_SEC`. |
| `project_dir` | no | Absolute path to a host folder bind-mounted via `PROJECT_MOUNT` (docker only). When set, channelmaster does not clone `repos:` or run cleanup — the folder is the agent's attached project, fully owned by the developer. See "Attached project folders" below. |

\* Either `role` or `role_file` is required for claude-code roles.

## Top-level fields

| Field | Description |
|---|---|
| `tt.url` | TT REST API URL. Injected at deploy time by the deploy script (not committed to repo). |
| `tt.ws_url` | Optional WebSocket base URL. Derived from `tt.url` if omitted. |
| `auth.mode` | `env`, `local`, or `openbao`. See Auth modes below. |
| `profile` | Optional stable key for the user token store (`~/.config/ttcm/tokens.yaml`). Defaults to the config folder's basename, which is usually what you want. |
| `mcp_server` | Path to `server.py` inside the container. Default `/opt/toptic-mcp/server.py`, where the image puts it. |
| `mcp_channel_server` | Path to `channel.py` inside the container (channels mode only). Default `/opt/toptic-mcp/channel.py`. |
| `bus.socket_dir` | Where per-role Unix sockets live (usually left at default). |
| `defaults.timeout` | `timeout` for on_demand roles that don't set their own (3600 when omitted). |

## Attached project folders

For docker deployments you can attach an existing host folder as an agent's
working project — the agent sees it at the same path as on your host and edits
persist directly.

Setup:

```yaml
# channelmaster.yaml
roles:
  dev:
    runtime: claude-code
    mode: channels
    role_file: roles/dev.md
    project_dir: /home/me/PycharmProjects/myrepo
```

Launch with `ttcm docker configs/myconfig --mount /home/me/PycharmProjects`,
or set `PROJECT_MOUNT` in the environment before `bash deploy/docker.sh`.

Channelmaster:
- appends an "Attached Project" block to the agent's CLAUDE.md pointing at
  `project_dir`
- does **not** clone `repos:` for that role (they're redundant)
- does **not** run `git reset` / branch cleanup against the host folder
- does **not** sync documents into it (workspace document sync stays in the
  managed agent workdir)

The agent lands at the managed workdir as usual; it `cd`s into `project_dir`
to work. Your local edits and the agent's edits share the same filesystem.

Kubernetes does not support this pattern directly — for k8s, populate a
PersistentVolumeClaim with your project contents and point `project_dir` at
its mount path inside the pod.

## Repo fields

Each entry under `repos:` is an object:

```yaml
repos:
  - url: git@example.com:org/repo.git
    path: myrepo                  # subdir under the agent workdir
    branch: develop               # default branch to reset to
    reset_branch: true            # git reset --hard origin/<branch> before every session
    cleanup_branches: true        # delete local feature branches before every session
```

| Field | Default | Description |
|---|---|---|
| `url` | — | Git remote URL (SSH or HTTPS) |
| `path` | the repo's name from the URL | Subdirectory under the agent workdir to clone into; the session starts in the first repo's. Not `.` and not `documents/` or below: the workdir's `documents/` holds the synced TT documents and must stay outside every repo |
| `branch` | `main` | Branch to keep and reset to between sessions |
| `reset_branch` | `true` | Before each session: checkout `branch` and hard-reset to `origin/<branch>` |
| `cleanup_branches` | `true` | Before each session: delete all local branches except `branch` |

**Opting out:** Set `reset_branch: false` / `cleanup_branches: false` if agents need long-lived
local state (a multi-session task on one feature branch, uncommitted work you want to keep).
Branch deletions always log the SHA before running, so recovery via
`git update-ref refs/heads/<name> <sha>` is possible from the reflog.

## Session modes

**channels** (default) — persistent session. The agent runs indefinitely and receives
TT events in real-time via Claude Code's channel protocol. Use `restart_at` for a
daily session recycle. Crash-loop protection pauses the role after 3 crashes in 15 min.

**on_demand** — one-shot session. Spawns when events accumulate past the debounce
window (60s), processes them, and exits. The `heartbeat` cron triggers a session even
without events. Uses claude's `--print` flag internally. Good for scheduled jobs.

## The python runtime

`runtime: python` runs the role's `command` instead of a Claude Code session,
the way on_demand runs one: when events accumulate past the debounce window or
a heartbeat fires. The program starts in the agent workdir (or its first repo)
with `TOPTIC_TOKEN` and `TOPTIC_API_URL` set and is stopped after `timeout`.
It gets no event text, so it reads what it needs from the toptic.ai API
itself.

```yaml
  report-script:
    runtime: python
    command: ["python3", "/app/scripts/weekly_report.py"]
    heartbeat: "0 7 * * 1"
```

## Heartbeats

Heartbeats let a channels-mode agent check in on its own between chat events
(e.g., sweep the board for stagnation, look at notifications). They also work
for on_demand agents — there they trigger a one-shot session like the legacy
cron form.

Two config shapes are accepted:

**Legacy cron** (on_demand mode only, fixed prompt):

    heartbeat: "0 8 * * 1"             # Mondays, 08:00 UTC

**List form** (both modes, per-entry prompt — recommended for v0.2+). Each
entry uses one of two scheduling shapes:

    heartbeat:
      # Duration-based — "every N while inside the hours window".
      - cadence: 2h                    # 30s / 5m / 2h / 1d
        prompt_file: prompts/sweep.md  # relative to this config dir; re-read each fire
        hours: "08-24"                 # optional; end=24 means "through end of day"
        timezone: Europe/Zurich        # optional IANA tz; defaults to UTC
        weekdays: [Mon, Tue, Wed, Thu, Fri]   # optional; soft-skip otherwise

      # Anchored daily — "at this wall-clock time, once per day".
      - at: "09:00"
        prompt_file: prompts/morning.md
        timezone: Europe/Zurich
        weekdays: [Mon, Tue, Wed, Thu, Fri]

Exactly one of `cadence` / `at` per entry. `hours` is cadence-only — the
`at` form already pins a specific time. `weekdays` works with both; out-of-set
is a soft skip (state isn't advanced).

The list-form scheduler persists last-fired times in
`{workdir_base}/heartbeat_state.json`, so a restart followed by long-enough
downtime fires immediately (fire-if-stale) and a short downtime waits out the
remainder of the cadence. For `at` entries, a cold-start past today's anchor
waits for tomorrow's anchor rather than catching up (less spammy on deploy).
Cadence entries keep their schedule: each fire counts from the slot it was
due at, not from the moment the 10-second main loop noticed it, and after a
downtime of several cadences an entry fires once and carries on from the
latest missed slot. So entries started together (a `1h` and a `15m`) stay
due together. Multiple list entries per agent are supported.

In channels mode a heartbeat is delivered as a `<channel event_type="heartbeat"
origin="heartbeat" ...>` tag with no chat_id — the agent decides where to act
based on what it finds. If a previous heartbeat hasn't been consumed yet, new
fires are coalesced (queue holds at most one heartbeat per agent). Entries
due at the same time are coalesced too: only the first listed one is
delivered, so list the one that covers the others first.

## wake_on triggers

Controls which events reach the agent. If omitted, all events match — the agent
sees every event and decides how to respond based on its role instructions.

`wake_on` only narrows among the events in the table below. What channelmaster does not
know as an event never reaches an agent, with or without `wake_on`: a type toptic.ai sends
that is not in the table (for example the automatic title of a topic, or a type added to
toptic.ai later), a deleted chat message, and anything that can't be read. The first time
such a type is seen, channelmaster logs it at INFO (`ignoring unknown — type '...'`), so a
new toptic.ai event that agents should get shows up in the log.

**Recommended approach:**

For **channels** agents we recommend omitting `wake_on` entirely. The agent is always
running and can handle deciding what to act on via its role file. Filtering at the
config level risks silently dropping important messages (e.g., a group chat announcement
that doesn't match any trigger). To control what an agent sees, manage its group
membership on TT instead — that's the right layer for visibility control.

For **on_demand** agents, `wake_on` is more useful: it controls what triggers a session
spawn, which has a real cost (starting a fresh process). A report bot that only runs on
schedule and DMs should not spawn a session for every group chat message.

That said, `wake_on` works for both modes. Just be aware of what gets silently dropped.

**Of the task and notification triggers, only `task_assigned` and `task_commented` fire
today.** toptic.ai's event stream carries chat messages, topic posts and a task event when
someone else assigns a task to the agent or comments on a task assigned to it; that event
names its notification, which is marked read once the session has it. `task_created`,
`task_completed`, `task_any` beyond those two and `notification` need events toptic.ai
doesn't send yet. A role that must react to other task changes (a lane move) still uses a
heartbeat that checks its notifications, as the development-team and solo-developer
templates do: events wake it, the heartbeat catches anything missed.

**Available triggers:**

| Trigger | Fires on | Urgency |
|---|---|---|
| `dm_received` | Direct message (needs TT `group_type` support) | urgent |
| `mention` | `@agent_name` in a message | urgent |
| `message_received` | Any message in a group the agent is in | high |
| `reaction_received` | Emoji reaction on a message (not passed to agents at present: toptic.ai's event doesn't say who reacted) | — |
| `post_request` | Topic post assigned to agent as responder | high |
| `task_assigned` | Task assigned to this agent by someone else | high |
| `task_commented` | Someone else commented on a task assigned to this agent | high |
| `task_created` | Any task created in the project (not sent by toptic.ai yet) | high |
| `task_completed` | Any task moved to done (not sent by toptic.ai yet) | high |
| `task_any` | Any task event (not sent by toptic.ai yet) | high |
| `notification` | TT system notification (not sent by toptic.ai yet) | medium |

An edited chat message has no trigger of its own. It reaches the agent only from a one-to-one
chat (a DM, or the owner's own chat with the agent) or when the edited text mentions the agent,
as a `message_edit` event with the new text. It counts under the trigger a new message like it
has: `mention`, `dm_received` in a DM, `message_received` in the owner's chat with the agent.
Other edits in a group never reach an agent.

Invalid trigger names are rejected at startup with a helpful error.

## Extensions: MCP servers, skills, plugins

Per-role extensions let you add tools, commands, and integrations to specific
agents without changing channelmaster itself. Extra MCP servers are added to the
agent's `.mcp.json`; skills and plugins are copied into the agent's `.claude/`
folder at bootstrap. The `extensions-example/` template uses all three.

### Extra MCP servers

Beyond the core `toptic` + `toptic-channel` MCPs, you can wire up any MCP
server per role. Useful for giving a manager agent Jira access, a developer
agent GitHub access, etc.

```yaml
roles:
  developer:
    mcp_servers:
      github:
        command: node
        args: ['/opt/mcp/github/index.js']
        env:
          GITHUB_TOKEN: "${GITHUB_TOKEN}"
      postgres:
        command: python3
        args: ['/opt/mcp/postgres/server.py', '--read-only']
      deploy:
        command: python3
        args: ['mcp/deploy.py']    # configs/my-deploy/mcp/deploy.py
```

- Each entry's spec must have `command`. `args` and `env` are optional.
- `command` is not resolved against the config folder. It must be a program on
  the `PATH` in the container, such as `python3` or `node`, or an absolute path.
- Names `toptic` and `toptic-channel` are reserved — attempting to override
  them logs a warning and is ignored.
- Entries are merged into the generated `.mcp.json` and listed under
  `enabledMcpjsonServers` in `.claude/settings.local.json` so Claude Code
  auto-approves them on first launch.
- Claude Code starts the server in the agent's workdir, not in the config
  folder. So when the config loads, an `args` entry that names a file or folder
  in the config folder, such as `mcp/deploy.py`, is made absolute. This applies
  to any relative argument: a plain word such as `serve` also becomes a path if
  the config folder holds a file or folder of that name.
- A relative argument below `mcp/` that does not exist, such as a misspelt
  `mcp/deplyo.py`, stops the deploy. So does a relative argument that leaves
  the config folder and exists there, such as `../shared/deploy.py`. Any other
  argument that names nothing in the config folder, such as `--read-only` or a
  port, is passed on as it is.
- Keep server scripts and the modules they import together in `mcp/`. That
  folder is always shipped whole. A script elsewhere is shipped alone, without
  its helpers.
- Keep virtualenvs out of `mcp/`. Their links point outside the config folder,
  which stops the k3s deploy. Packages a server needs belong in the image.

### Skills

Skills are markdown files loaded on-demand by Claude Code. Reference them
by path (relative to the config dir or absolute):

```yaml
roles:
  developer:
    skills:
      - skills/commit            # configs/my-deploy/skills/commit/SKILL.md
      - skills/write-tests       # configs/my-deploy/skills/write-tests/SKILL.md
      - /opt/shared-skills/review-pr
```

Each listed path is copied verbatim into `{workdir}/.claude/skills/<basename>/`.
A missing relative path stops the deploy. An absolute path is only checked when
the agent starts. See "How the files reach the agent" below.

### Plugins

Same pattern as skills but targeting `{workdir}/.claude/plugins/<basename>/`.
Plugins bundle commands, agents, skills, hooks, and MCP servers into one
directory and are discovered by Claude Code's plugin system.

```yaml
roles:
  manager:
    plugins:
      - plugins/project-management   # your custom plugin
      - /opt/shared-plugins/standup  # shared across multiple roles
```

### When to use which

- **mcp_servers** — runtime tool access (query a DB, hit an external API, etc.)
- **skills** — reusable know-how ("how to commit", "how to review a PR")
- **plugins** — bundles of the above + commands/hooks, meant to be installed as one unit

### How the files reach the agent

Both backends ship the extension files from the config folder:

- **Docker** mounts the whole config folder, read-only, at `/app/config` in the
  container, as it is.
- **Kubernetes:** `deploy/k8s.sh` packs the files the roles list under `skills`,
  `plugins` and `mcp_servers`, and the `mcp/` folder, into an archive. It ships
  the archive in the ConfigMap `<profile>-channelmaster-extensions`, and the
  container unpacks it under `/app/config`. Every deploy writes this ConfigMap,
  empty when there is nothing to ship, and `ttcm stop` removes it.

**Rules on both backends.** Both deploys check these before they build the
image, and stop when one is broken. The message names the role and the path.

- A relative path is resolved against the config folder.
- A skill or plugin path must stay inside the config folder. A path that leaves
  it, such as `../shared/skills/commit`, stops the deploy: docker mounts only
  the config folder, and k3s ships only files from it.
- A listed skill or plugin that does not exist stops the deploy.
- MCP server arguments follow the rules in "Extra MCP servers" above.
- An absolute path names a file in the container image. It is not checked at
  deploy time and not shipped.

**Rules on k3s only.** These are checked when the archive is built. Docker
mounts the folder as it is instead, so there a symlink must resolve inside the
container, where the config folder is `/app/config`. A link to a file outside
the folder, or an absolute link to a path on the host, does not.

- The `mcp/` folder is shipped whole, dotfiles included, so helper modules
  that a server script imports arrive too. `__pycache__` folders are left out.
- A symlink that points inside the config folder is shipped as the file or
  folder it points to. A symlink that points outside the folder, or to nothing,
  stops the deploy.
- Only regular files and folders are shipped. A named pipe, socket or device
  file stops the deploy.
- Files arrive with mode 644, or 755 if they are executable. Folders get 755.
- `channelmaster.yaml` itself is never packed; it reaches the pod on its own.
- The packed archive may be at most 188,160 bytes, compressed. A larger one
  stops the deploy: `kubectl apply` keeps a copy of the ConfigMap in an
  annotation that holds at most 256 KiB.

**Keep credentials out of the config folder.** On k3s everything shipped lands
in a ConfigMap. A ConfigMap is not a Secret: anyone who can read ConfigMaps in
the namespace can read the files. Pass a credential to an MCP server through
`mcp_servers.*.env` as `${VAR}`, not as the value. Claude Code fills it in from
the agent's environment when it starts the server. That environment holds only
an allowlist of variables; see "What an agent's environment contains" in the
[security notes](../README.md#security-notes).

### Missing files at start

Channelmaster checks the skills and plugins again when it sets up each agent.
This catches a file that went missing after the deploy (docker mounts the
config folder as it is now, not as it was at deploy time) and runs on bare
metal, where no deploy script runs. A missing skill or plugin is then an error,
not a warning: the log shows `Bootstrap failed:` with the role and the path,
and none of that role's skills or plugins are installed or removed on that
start. The agent still starts, with its settings written and with the
extensions it had before. Fix the path and restart.

### Removing an extension

When you remove a skill or plugin from a role, the next start deletes the copy
that channelmaster made in the agent's `.claude/` folder. Channelmaster records
what it installed in `.claude/.channelmaster-extensions.json` and only deletes
what that record names. Skills and plugins that the agent or you put there are
kept.

The record starts with the first start of a channelmaster version that writes
it. Copies made by an older version are not in it and stay; delete those by
hand once. If the record cannot be read, nothing is deleted on that start.

## Role files

Role descriptions live in separate `.md` files referenced from the config:

```yaml
roles:
  developer:
    role_file: roles/developer.md
```

Paths resolve relative to the config file's directory. The file's text becomes the Role
section of the agent's CLAUDE.md as it is; nothing in it is substituted.

## Include files

Shared files can be appended to every role's CLAUDE.md. This is where **team-specific
workflow** lives — kanban lane conventions, git branching rules, coding standards. The
bootstrap template only ships universal mechanics (channels preamble, memory guidance,
a generic "projects and tasks on TT" primer); anything opinionated about *your* team
goes here.

```yaml
roles:
  developer:
    include_files:
      - shared/kanban-workflow.md       # lane transitions, who moves what
      - shared/git-rules.md             # branch naming, base branch, push rules
      - shared/coding-standards.md      # style, formatting, testing expectations
```

Each config folder has its own `shared/` subdirectory — what's shared in one deployment
doesn't have to exist in another. Roles that don't need workflow conventions (research
bots, report bots) just omit `include_files:`.

**Why not hardcode workflow in bootstrap?** Lanes are editable per project on TT
(`Backlog/In Progress/Review/Done/Blocked` is just one convention). Different teams
use `develop` vs `main` as base branch. Solo agents don't need a Manager/Reviewer/Tester
hierarchy. Keeping workflow files per-config makes each deployment self-describing.

## Context

Optional dict of role-specific hints. Only include things the agent genuinely can't
discover via the TT API. Agents discover projects, teammates, and groups automatically
and remember them via Claude Code's built-in memory.

```yaml
context:
  local_env_url: "http://localhost:8888"
  test_user_username: "tester"
```

Don't put secrets in context: it is written in plain text into the agent's CLAUDE.md.
Channelmaster passes no secrets to a role besides its own toptic.ai token (the
environment of an agent session is limited to a fixed allowlist), and chat messages are
no place for passwords either. If an agent needs a credential, such as the development
team's tester logging in to a test environment, provide it outside toptic.ai and outside
the config, for example as a throwaway account that only exists in that environment.

## Auth backends

Auth is configured by deploy tooling, not the user config. What you'll see:

**Docker** — env mode. Deploy script writes `TT_TOKEN_{ROLE_NAME}` env vars
into `docker/.env` (role name uppercased, dashes → underscores). The pod reads
them on startup. `ttcm token set <profile> <role>` caches tokens in
`~/.config/ttcm/tokens.yaml` so you don't get prompted each deploy.

**Kubernetes** — `deploy/k8s.sh` prompts for OpenBao vs. env and injects the
right `auth:` block into the resolved overlay yaml:
- **OpenBao** (preferred when available) — tokens stored at
  `secret/channelmaster/<profile>/agents/<role>`, fetched at runtime via
  k8s-auth role `channelmaster-<profile>`.
- **Env** — tokens exposed to the pod via a Secret + `envFrom` (same
  `TT_TOKEN_<ROLE>` shape as docker).

Your config yaml never mentions tokens, URLs, or backends — keep it focused
on roles, repos, and behavior.

## Deployment

### Bare metal

Needs Python with `requirements.txt` installed, `tmux` and the `claude` CLI on the
host. Point `mcp_server` / `mcp_channel_server` in your config at this repository's
`toptic_mcp/server.py` and `toptic_mcp/channel.py`, then:

```bash
export TT_URL=https://toptic.ai/api/v1      # the deploy scripts inject this otherwise
export TT_TOKEN_MANAGER=tt_live_...          # one TT_TOKEN_<ROLE> per role
export ANTHROPIC_API_KEY=sk-ant-...          # or log in with `claude auth login`
python -m channelmaster.main --config configs/my-setup/channelmaster.yaml
```

### Docker Compose

```bash
ttcm docker configs/my-setup
# or, without ttcm:
bash deploy/docker.sh configs/my-setup
```

Interactive script: picks a config (or uses the arg), prompts for TT URL, checks the
extension files, collects missing tokens, verifies agent identity via TT `GET /me/`, sets up SSH keys if the
config has `repos:`, builds the Docker image, generates `docker/.env`, and runs
`docker compose up`.

### Kubernetes

```bash
ttcm k8s configs/my-setup
# or, without ttcm:
bash deploy/k8s.sh configs/my-setup
```

Targets k3s (the image is imported with `k3s ctr`). Same interactive flow, plus:
secret management through an OpenBao already running in the cluster (pod `openbao-0`)
or plain env vars, kustomize overlay generation, `kubectl apply`, and OpenBao K8s auth
configuration for agent token lookup at runtime.
