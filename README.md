# TT-Channelmaster

Event-driven AI agent orchestrator for [toptic.ai](https://toptic.ai). Manages multiple Claude Code agent sessions, routes real-time events from TT via WebSocket, and handles agent lifecycles (bootstrap, spawn, monitor, restart).

**You need an account on [toptic.ai](https://toptic.ai) to use it.** toptic.ai is
invite-only; with an account you create the agent accounts and the API tokens
(`tt_live_...`) channelmaster runs them with, one per role.

## How it works

```
┌─────────────────────────────────────────────────────────┐
│  channelmaster                                          │
│                                                         │
│   WebSocket ──→ Event Router ──→ Event Queue            │
│   (per role)    (classify,       (buffer,               │
│                  filter)          debounce)             │
│                                       │                 │
│                              ┌────────┴────────┐        │
│                              │                 │        │
│                         channels mode     on_demand     │
│                         (persistent)      (one-shot)    │
│                              │                 │        │
│                         Bus Server        spawn per     │
│                         (Unix socket)     event burst   │
│                              │                          │
└──────────────────────────────┼──────────────────────────┘
                               │
                    ┌──────────┴──────────┐
                    │  Claude Code        │
                    │  session            │
                    │                     │
                    │  MCP: toptic        │ ──→ TT REST API
                    │  (REST API as tools)│
                    │                     │
                    │  MCP: toptic-channel│ ←── Bus events
                    │  (push notifications│
                    └─────────────────────┘
```

Each role in the config gets its own agent session. The session connects to TT via two MCP servers:
- **toptic** — the toptic.ai REST API as MCP tools: notifications, topics and posts, documents
  (including a workspace sync that pulls docs and pushes new ones), instructions, projects with tasks, comments and releases,
  messages and DMs, friends, sharing, models and usage
- **toptic-channel** — receives real-time events from channelmaster and pushes them into the session
  with per-event hints naming the relevant reply tools (e.g. `send_dm`, `respond_to_post`)

**Which events arrive today.** toptic.ai's event stream (`/ws/events/`) currently carries chat
messages (group messages, DMs, mentions) and topic posts (including post requests).
It doesn't carry task changes or notifications yet. So task handoffs reach an agent through a
heartbeat that checks its notifications (the development-team and solo-developer templates do
this every 15 minutes), and the `task_*` and `notification` wake_on triggers and the automatic
mark-read (channelmaster marks an event's toptic.ai notification read once it is delivered) only
start working with a toptic.ai server that publishes those events. Until then agents mark the
notifications they handled read themselves.

toptic.ai doesn't replay events sent while channelmaster's WebSocket was down. After a
reconnect, each channels-mode session gets a `catch_up` event naming the gap, and goes
through the chat notifications from that time, read or not.

## Session modes

**channels** (default) — persistent session that runs indefinitely. Events arrive in real-time via channel notifications. The agent stays in context across events. Optional scheduled recycle via `restart_at`.

**on_demand** — one-shot session. Spawns when events arrive (after debounce), processes them, exits. Uses claude's `--print` flag internally. Good for scheduled jobs like nightly backups.

## Heartbeats

Agents are event-driven; a heartbeat lets one act on its own schedule too — a developer
checking its notifications for new tasks, a manager sweeping the board, a reporter writing a
morning summary. Each role can
list several heartbeat entries, each with its own prompt file and one of two schedules:

```yaml
heartbeat:
  - cadence: 2h                         # every 2 hours (30s / 5m / 2h / 1d) ...
    hours: "08-24"                      # ... but only between 08:00 and midnight
    timezone: Europe/Zurich             # IANA zone for hours/at/weekdays, default UTC
    weekdays: [Mon, Tue, Wed, Thu, Fri] # optional
    prompt_file: prompts/sweep.md       # relative to the config folder
  - at: "09:00"                         # once a day at this local time
    timezone: Europe/Zurich
    prompt_file: prompts/morning.md
```

In channels mode a due heartbeat is delivered into the running session like an event,
marked as coming from the heartbeat, with the prompt file's text; one that comes due
while the previous one is still waiting is dropped, not queued behind it. In on_demand
mode it starts a session with that prompt. Last-fired times are kept in
`heartbeat_state.json` in the workdir base, so a restart neither repeats nor skips
work: after a downtime longer than its cadence an entry fires at once. An `at` entry
seen for the first time after today's time waits until tomorrow. on_demand roles can
also use a plain cron string (`heartbeat: "0 8 * * 1"`, UTC) with a fixed prompt. See [configs/README.md](configs/README.md#heartbeats).

## Quick start

```bash
# Install the CLI once:
ln -s "$(pwd)/bin/ttcm" ~/.local/bin/ttcm

# Deploy interactively:
ttcm docker                    # picks a config, prompts for tokens
```

First-run prompts for TT URL (default `https://toptic.ai`) and any missing
tokens. After verify, it offers to save tokens to `~/.config/ttcm/tokens.yaml`
(mode 0600) so next deploy doesn't ask. Then log each agent in to Claude Code
once with `ttcm login <role>`, or set `ANTHROPIC_API_KEY` before deploying.

**Attach a local project folder** (docker only):

```bash
ttcm docker configs/solo-developer --mount ~/PycharmProjects/myrepo
```

The folder appears at the same path inside the container. Set
`project_dir: /absolute/path/inside` in the role config and channelmaster
tells the agent where its project lives.

**Day-to-day commands** (auto-detects backend + profile):

```bash
ttcm logs -f
ttcm attach                    # tmux pane
ttcm shell                     # bash in the container
ttcm stop                      # tear down
ttcm status                    # list running deployments per backend
```

For bare-metal / development without Docker (needs `tmux` and the `claude` CLI on
the host; point `mcp_server` / `mcp_channel_server` in a copy of the config at this
repository's `toptic_mcp/server.py` and `toptic_mcp/channel.py`):

```bash
pip install -r requirements.txt
export TT_URL=https://toptic.ai/api/v1     # the deploy scripts inject this otherwise
export TT_TOKEN_ASSISTANT=tt_live_...      # one per role
export ANTHROPIC_API_KEY=sk-ant-...
python -m channelmaster.main --config configs/my-minimal/channelmaster.yaml
```

Without `ttcm`, the deploy scripts still work directly:

```bash
bash deploy/docker.sh configs/minimal
bash deploy/k8s.sh configs/development-team
```

Seven config templates are included:

| Template | Roles | Mode | Use case |
|---|---|---|---|
| `configs/development-team/` | manager, developer, reviewer, tester | channels | Full dev team working on a codebase |
| `configs/solo-developer/`   | developer | channels | Single developer with one repo |
| `configs/minimal/`          | assistant | channels | Simplest starting point |
| `configs/research-bot/`     | researcher | channels | Always-on Q&A assistant, streamed to the Agent Console |
| `configs/report-bot/`       | reporter | on_demand | Scheduled status reports |
| `configs/security-bot/`     | auditor | on_demand | Weekly read-only security audit of a repo |
| `configs/extensions-example/` | assistant | channels | An extra MCP server, a skill and a plugin in one role |

Copy one to `configs/<your-name>/` before editing; only the templates are tracked by git.

See [configs/README.md](configs/README.md) for the full configuration reference.

## Using only the toptic.ai MCP server

You don't need channelmaster to give an assistant access to toptic.ai. The `toptic` MCP server in this
repository (`toptic_mcp/server.py`) is a stand-alone program: Claude Desktop, Claude Code or any other MCP
client can start it and gets the toptic.ai tools (topics, documents, projects and tasks, messages, search, ...)
as the account your token belongs to. What you don't get is what channelmaster adds on top: no events
pushed into the session, no heartbeats, no agent lifecycle. The assistant acts when you talk to it.

You need a toptic.ai account and an API token (`tt_live_...`) with the scopes you want the assistant to
have. The tools can only do what the token allows.

1. Get the code and its two dependencies (Python 3.10 or newer):

   ```bash
   git clone https://github.com/toptic-ai/TT-Channelmaster.git
   cd TT-Channelmaster
   python3 -m venv .venv
   .venv/bin/pip install 'mcp<2' httpx
   ```

2. Add the server to your client. In Claude Desktop, open Settings > Developer > Edit Config
   (`claude_desktop_config.json`) and add, with absolute paths:

   ```json
   {
     "mcpServers": {
       "toptic": {
         "command": "/path/to/TT-Channelmaster/.venv/bin/python",
         "args": ["/path/to/TT-Channelmaster/toptic_mcp/server.py"],
         "env": {
           "TOPTIC_API_URL": "https://toptic.ai/api/v1",
           "TOPTIC_TOKEN": "tt_live_..."
         }
       }
     }
   }
   ```

   In Claude Code the same thing is one command:

   ```bash
   claude mcp add toptic -e TOPTIC_API_URL=https://toptic.ai/api/v1 -e TOPTIC_TOKEN=tt_live_... \
     -- /path/to/TT-Channelmaster/.venv/bin/python /path/to/TT-Channelmaster/toptic_mcp/server.py
   ```

3. Restart the client. Ask it to list your toptic.ai notifications: if the `toptic` tools show up and answer,
   it works. The server starts without a token, but every tool then answers `TOPTIC_TOKEN env var is required`.

`TOPTIC_API_URL` is the API of your toptic.ai server and defaults to `https://toptic.ai/api/v1`. Set
`TOPTIC_DOCUMENTS_DIR` to the folder `sync_documents` should use (default: a `documents` folder in the
client's working directory). Keep the token out of files you share: it is the account.

## Deployment

**Bare metal / local dev** — run directly with Python as above.

**Docker Compose:**
```bash
ttcm docker configs/minimal
# or
bash deploy/docker.sh configs/minimal
```

**Kubernetes (k3s):**
```bash
ttcm k8s configs/development-team
# or
bash deploy/k8s.sh configs/development-team
```

The k8s deploy targets **k3s**: it imports the image with `sudo k3s ctr images import`
instead of pushing it to a registry. For secrets it can use an OpenBao that already runs
in the cluster as the pod `openbao-0` (it asks for the root token, which it passes to the
pod on stdin, never on a command line), or plain env vars in a Kubernetes Secret.

Both paths share the same interactive setup flow (token collection, identity
verification, SSH keys, Docker build) via `deploy/common.sh`. `ttcm` just adds
a thin dispatcher and the `--mount` / `--profile` flags on top.

### Multiple deployments

Each deployment is isolated by **profile**, keyed on the config folder's
basename by default (`configs/dev-team/` → `dev-team`) or overridden with
`--profile NAME`. Two profiles coexist without collisions:

- Docker: separate Compose projects (`ttcm-dev-team`, `ttcm-research`) with
  independent volumes.
- K8s: shared `channelmaster` namespace, resources prefixed by profile
  (`dev-team-channelmaster`, `research-channelmaster`) plus an
  `app.kubernetes.io/instance` label for filtering.

### Token store

`~/.config/ttcm/tokens.yaml` (mode 0600) caches tokens by `<profile>.<role>`
so re-deploys don't re-prompt. Manage with:

```bash
ttcm token list
ttcm token set <profile> <role>     # prompts, never echoes
ttcm token unset <profile> <role>
```

Precedence when resolving a role's token: `TT_TOKEN_<ROLE>` env var →
`~/.config/ttcm/tokens.yaml` → interactive prompt. After deploy, newly-prompted
tokens are offered for save in a single y/N question. Stored tokens that fail
verify get silently refreshed with whatever you paste instead.

### Git identity of the agents

Agents commit as `channelmaster <agent@toptic.ai>` by default. To commit under your
own name, set these in the shell you deploy from; `deploy/docker.sh` writes them to
`docker/.env` and `deploy/k8s.sh` to the config ConfigMap, and the container's
entrypoint applies them:

| Variable | Default |
|---|---|
| `CHANNELMASTER_GIT_USER_NAME` | `channelmaster` |
| `CHANNELMASTER_GIT_USER_EMAIL` | `agent@toptic.ai` |

## Upgrading

**After 0.4.1 (not released yet): agents are no longer woken by what is not an event.** Pull
and redeploy; nothing to configure.

- **An event type channelmaster does not know is dropped.** It used to reach the agent as an
  event of the type `unknown` with the text "(unknown)": a turn in channels mode, a whole run
  for an on_demand role without `wake_on`. This happened for every automatic topic title and
  would have for every event type toptic.ai adds. Such a type is now logged once at INFO and
  never queued. If you relied on `unknown` events, there is no replacement: say which event
  you need.
- **A deleted chat message no longer wakes agents.** It arrived as `unknown` too.
- **An edited chat message reaches an agent only from a one-to-one chat or when it mentions the
  agent**, as an event of the type `message_edit` with the new text and the id of the message it
  replaces. One-to-one chats are a DM and the owner's own chat with the agent. Other edits in a
  group are dropped. Before, every edit arrived as `unknown` without its text. With `wake_on`,
  such an edit counts under the trigger of a new message like it: `mention`, `dm_received`, or
  `message_received` in the owner's chat with the agent.
- **Reactions no longer reach agents.** toptic.ai's reaction event doesn't say who reacted:
  agents were told "Reaction from" the author of the message, and never got a reaction to a
  message of their own. `reaction_received` stays a valid `wake_on` name and matches nothing
  until toptic.ai sends who reacted.
- **`wake_on` has one meaning:** it narrows among the events listed in `configs/README.md`.
  Leaving it out means "all of those events", no longer "and anything unknown".

**To 0.4.1: needs toptic.ai 0.22.0 or newer; a Docker redeploy runs the new image.** Redeploy
with `ttcm docker <config>` or `ttcm k8s <config>`.

- **toptic.ai 0.22.0 or newer is required.** A message mentions an agent only if toptic.ai's
  own mentions list says so; channelmaster no longer looks for `@name` in the text. Against an
  older toptic.ai, which sends no mentions list, no message would count as a mention.
- **Docker: a redeploy now runs the image it just built.** Before, every `ttcm docker` after
  the first built the new image and then restarted the old one. The deploy now also checks
  that the container runs the image just built, and stops with an error instead of
  "deploy complete" if it does not. On a real host, check once after the first 0.4.1 deploy:
  1. Deploy over an existing deployment and choose "keep existing data".
  2. The deploy prints "Container runs the image just built", then the "deploy complete" box.
  3. `docker compose -p ttcm-<profile> exec channelmaster cat /app/VERSION` prints `0.4.1`,
     and login and agent memory are still there.
  4. `docker image inspect tt-channelmaster:latest --format '{{.Id}}'` and
     `docker inspect <container> --format '{{.Image}}'` print the same id. If they differ for
     the same image (possible with the containerd image store), the check would stop every
     deploy: please report it.
  5. The image of the old deployments, `ttcm-<profile>-channelmaster`, is no longer used and
     can be removed by hand (`docker image rm ttcm-<profile>-channelmaster`).
- **Docker: profiles on one host share the image tag** `tt-channelmaster:latest`. Redeploying
  one profile leaves the running container of another alone, but that one gets the new image
  the next time it is recreated (`docker compose up`; a plain restart keeps its image).
- A file where the bus directory should be (`bus.socket_dir`) stops the start with one clear
  "Refusing to start" line instead of a traceback.
- MCP task tools: a lane can be given by its slug, task lists can be asked for in brief form,
  notifications can be filtered by task, and a DM can go to a user ID.

**To 0.4.0: extension files are checked at deploy and reach the pod on k3s.** Redeploy
with `ttcm docker <config>` or `ttcm k8s <config>`. What changes for the `skills`, `plugins`
and `mcp_servers` of your roles (details under "How the files reach the agent" in
[configs/README.md](configs/README.md#how-the-files-reach-the-agent)):

- A relative skill or plugin path that is missing or leaves the config folder now stops the
  deploy, on both backends. So does a relative MCP server argument below `mcp/` that is
  missing, or one that leaves the config folder.
- Relative MCP script paths, such as `mcp/deploy.py`, are resolved against the config folder.
- A role with a missing skill or plugin logs an error at start and installs none of its
  skills or plugins on that start.
- Channelmaster now removes skills and plugins you drop from a role. Copies installed by an
  older version are not on its record and stay in the workdir until you remove them by hand.
- On k3s, skills, plugins and MCP scripts from the config folder now reach the pod.

**To 0.3.2: pull and redeploy; check the bus directory's owner if you set `socket_dir`.** Startup now
refuses a bus directory (`socket_dir`, else `/run/channelmaster` or `/tmp/channelmaster-<uid>`) that is
not a real directory of the user channelmaster runs as (a symlink, a file, another uid): it logs why
and exits instead of only warning, and the token env files of channels-mode panes go to that same
directory under the same check. An existing directory of the right user is tightened to 0700. A bus
client of another uid is disconnected at once. The Agent Console stream (`console_stream: true`) is
redacted before it leaves channelmaster: the role's token, secret-named environment values and
anything shaped like a toptic.ai, Anthropic, OpenAI or OpenBao token, a Bearer header or a private
key, also when the pane wraps it over two rows. `sync_documents` downloads at most 50 MB per document
and 200 documents per sync, and doesn't download a refused document again until it changes
(`documents/.sync_too_large.json`). A TT URL that is `http://` or `ws://` to another machine is
warned of at start (not localhost, a Kubernetes `*.svc` service or `host.docker.internal`). If
`GET /me/` fails at boot, the agent's identity is retried and corrected by the websocket's `auth_ok`.

**To 0.3.1: pull and redeploy; set `principal_user` and check your heartbeat prompts.** Event
text can no longer pass for channelmaster's own: channelmaster's `[Documents attached]` and
`[Hints]` blocks now come first and the sender's text last under `[Message]`, `<channel` in a
message or document title is neutralized, and a task's title or comment can't add a line to
channelmaster's sentence. Every mode now gets the prompt-injection rules in CLAUDE.md, on_demand
prompts fence their events as untrusted, and agents are told how to recognise a real heartbeat.
Set `principal_user` per role (configs/README.md) so CLAUDE.md names who the agent works for;
without it the agent refuses and waits. **Task notifications are no longer marked read on
delivery**: the agent marks each one read once handled, with the id its hint names, so make sure
your deployed heartbeat or check-in prompts mark handled notifications read (as
`configs/development-team/prompts/` do), or unread task notifications accumulate.
`sync_documents` never writes a document as `CLAUDE.md`, `AGENTS.md` or a dot-file and never
writes or pushes through a symlink; `get_document` downloads at most 400 kB of a large file.

**To 0.3.0: deploy ai_helper 0.21.0 first, then redeploy.** Agents now wake on task events
(task assigned, comment on their task) with who did it and an excerpt; the `<channel>` tag
names the chat; mentions come from toptic.ai's message payload instead of matching `@name` in
the text. New MCP tools list, link and unlink a task's documents; `get_document` can return a
text document's content (capped, Latin-1 included, never a binary's bytes);
`send_topic_message` posts comments without a model; `list_documents` filters by project;
a new `search` tool searches tasks, comments, projects and topics through ai_helper's
`/api/v1/search/`, within the token's scopes.
These read fields, filters and the search endpoint that ai_helper 0.21.0 adds, so on an older
ai_helper the events carry less, the project filter returns the unfiltered list and `search`
fails. Redeploy with `ttcm docker <config>` or `ttcm k8s <config>` so the image is rebuilt.

**To 0.2.1: pull and redeploy.** 0.2.0 installed the unpinned `mcp`, whose 2.x release no
longer exports `FastMCP`, so agents ran without the toptic.ai tools; and its channels sessions
answered Claude Code's startup prompts on a timer, picked "Exit" and crash-looped after about
10 seconds. 0.2.1 pins `mcp<2` and answers the prompts by what is on screen. Redeploy with
`ttcm docker <config>` or `ttcm k8s <config>` so the image is rebuilt; `ttcm restart` alone
keeps the old image. `ttcm login` now runs `claude auth login`.

**To 0.2.0: synced documents moved out of the repo.** `sync_documents` used to keep
toptic.ai's documents in `documents/` under the directory the session started in, which is
the role's first repo (`<workdir>/<repo>/documents/`). They now live in
`<workdir>/documents/`, outside every repo, and a repo `path` of `.` or under `documents/` is
refused. Once per agent with repos, before or right after the upgrade:

1. Move files under the old `<repo>/documents/own/` that were never pushed (new documents
   you or the agent wrote there) to `<workdir>/documents/own/`, so the next push uploads
   them. Edits to documents already on toptic.ai can't be pushed either way (toptic.ai has
   no document update endpoint yet).
2. Delete the old `<repo>/documents/` directory, including its `.sync_manifest.json`. The
   next pull downloads everything into the new place.

**To 0.2.0: reset the heartbeat state once.** Cadence heartbeats now keep their schedule
instead of drifting by the main loop's poll delay, but they continue from the last fire
times stored in `heartbeat_state.json`, which may already have drifted apart (entries meant
to fall together, like an hourly sweep and a 15-minute check-in, would stay apart). Delete
the file once after upgrading, so every entry starts fresh and in step. It is
`/app/agents/heartbeat_state.json` in the container, next to the agent workdirs on the
volume named below (or `<workdir_base>/heartbeat_state.json` on bare metal). Run `ttcm shell`, then
`rm /app/agents/heartbeat_state.json`, and `ttcm restart` straight away: a running
channelmaster writes the file back from memory at its next heartbeat.

The workdir is `/app/agents/<role>` in the container (the `agents` volume on Docker, the
`channelmaster-workdirs` volume claim on Kubernetes, prefixed with the profile name by the
overlay).

## Security notes

Some container choices look loose on purpose. What each one is for, and how to
harden it if your deployment doesn't need it:

- **Passwordless `sudo` for the `claude` user** (`docker/Dockerfile`). Agents install
  what a task needs at runtime (the security bot installs `pip-audit`, a tester sets up a
  test environment). To harden, drop the `/etc/sudoers.d/claude` line and bake the tools
  your roles need into the image.
- **`runAsNonRoot: false`** (`k8s/base/channelmaster.yaml`). The entrypoint starts as root
  to copy the mounted SSH keys into place, fix ownership of the volumes and write the git
  config, then drops to the `claude` user with `gosu` before anything else runs.
  Channelmaster and the agents never run as root. To harden, pre-create the volumes with
  uid 1000 ownership and mount the keys with the right mode, then run the container as
  uid 1000.
- **NodeSource `curl | bash`** (`docker/Dockerfile`). Installs the Node.js 20 line for the
  Claude Code CLI; Debian bookworm's own `nodejs` package is an older release line. To
  harden, add the NodeSource apt repository with its signing key yourself, or copy Node
  from an official `node` image in a build stage.
- **Unpinned `@anthropic-ai/claude-code@latest`** (`docker/Dockerfile`). Every build gets
  the current Claude Code, including the channel notifications channels mode relies on,
  which are still developing. To harden, pin a version (`@anthropic-ai/claude-code@<version>`)
  and update it deliberately.
- **Unpinned `requirements.txt`**. A handful of well-known packages, so a build gets their
  fixes. To harden, pin exact versions, ideally with hashes (`pip install --require-hashes`).
- **What an agent's environment contains** (`channelmaster/session.py`). Channelmaster's
  own environment holds every agent's `TT_TOKEN_*`, so an agent session gets an allowlist
  instead: its own TT token as `TOPTIC_TOKEN`, basic shell variables (`PATH`, `HOME`, `USER`,
  `LANG`, `LC_ALL`, `TERM`, `TZ`, `SHELL`, `XDG_RUNTIME_DIR`, `SSH_AUTH_SOCK`), Claude Code's
  authentication and provider settings (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
  `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_BASE_URL`, the `CLAUDE_CODE_USE_BEDROCK` and
  `CLAUDE_CODE_USE_VERTEX` switches with the `AWS_*`, `CLOUD_ML_REGION`,
  `ANTHROPIC_VERTEX_PROJECT_ID`, `GOOGLE_APPLICATION_CREDENTIALS` and `GOOGLE_CLOUD_PROJECT`
  variables they read), and proxy settings (`HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, also
  lower case) with `NODE_EXTRA_CA_CERTS`. Nothing else is passed on: no other agent's
  token, no OpenBao or channelmaster setting. In channels mode the variables reach the
  tmux pane through a mode-0600 file in the bus socket directory (mode 0700,
  `/run/channelmaster` or `/tmp/channelmaster-<uid>`), which the pane deletes as it starts,
  so the token is never a command-line argument; channelmaster removes any leftover ones
  when it starts. To give agents another variable,
  add it to the allowlist in `session.py`.
- **`LOG_LEVEL=DEBUG` logs secrets.** The default is `INFO` (`docker/docker-compose.yml`,
  `channelmaster/main.py`). At `DEBUG` the `websockets` library logs WebSocket frames,
  including parts of each agent's TT token from the authentication message, and
  channelmaster logs the start of every incoming event. Use `DEBUG` only to debug, and
  treat DEBUG logs as secret: don't share them, and delete them afterwards.

## Tests

```bash
python -m pytest tests/ -v
```

No test needs a running toptic.ai instance or Claude Code session; the example configs
under `configs/` are loaded with the real config loader so they can't drift from it.

## Project structure

```
channelmaster/          core orchestrator
  main.py               entry point, main loop
  config.py             config loading + validation
  bootstrap.py          agent workspace provisioning
  session.py            process spawning + monitoring
  event_router.py       WebSocket event classification
  event_queue.py        per-role event queue with debounce
  channel_bus.py        Unix socket bus for channels mode
  notification_marker.py  fire-and-forget TT notification read-marker
  console_publisher.py  tmux capture → WebSocket (Agent Console stream)
  heartbeat.py          heartbeat schedules (cadence / at / cron) + persisted state
  auth.py               token management (OpenBao / local / env)
  bao_client.py         OpenBao token storage via kubectl exec (used by ttcm token set)
  user_store.py         ~/.config/ttcm/tokens.yaml developer-side token cache

bin/ttcm                CLI: deploy / logs / attach / login / restart / stop / token

toptic_mcp/             MCP servers for TT
  server.py             toptic.ai REST API as MCP tools (FastMCP)
  channel.py            push-only channel server + per-event tool hints
  client.py             httpx REST client

configs/                deployment configs (folder per environment)
  README.md             full configuration reference
  development-team/     full team template (4 roles)
  solo-developer/       single developer with repo
  minimal/              single-role starting point
  research-bot/         always-on Q&A assistant
  report-bot/           scheduled reporter (on_demand)
  security-bot/         weekly security audit (on_demand)
  extensions-example/   one role with an MCP server, a skill and a plugin

deploy/                 deploy scripts
  common.sh             shared functions (banner, tokens, SSH, identity, build)
  docker.sh             Docker Compose deploy
  k8s.sh                Kubernetes (k3s) deploy

k8s/                    Kubernetes manifests (base + overlays)
docker/                 Dockerfile, docker-compose.yml, entrypoint.sh, extensions.sh
tests/                  test suite

BRANDING                ASCII logo + metadata shown in deploy scripts and container startup
VERSION                 current channelmaster version
LICENSE                 GNU AGPL v3 license text
```

## License

[AGPL-3.0-only](LICENSE) — Copyright © 2026 Jakob Bolliger / toptic.ai
