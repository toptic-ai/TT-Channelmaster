#!/bin/bash
# TT-Channelmaster — shared deploy functions
# Sourced by deploy/docker.sh and deploy/k8s.sh. Not run directly.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VERSION="$(cat "${REPO_ROOT}/VERSION")"

# Optional git identity for the agents' commits. When set in the deploying
# shell, the deploy scripts pass them into the container, where
# docker/entrypoint.sh falls back to its default identity without them.
GIT_IDENTITY_VARS="CHANNELMASTER_GIT_USER_NAME CHANNELMASTER_GIT_USER_EMAIL"

# ── Colors and helpers ───────────────────────────────────────────────────────

G='\033[0;32m'; Y='\033[0;33m'; R='\033[0;31m'; C='\033[0;36m'
B='\033[1m'; DIM='\033[2m'; D='\033[0m'

step()  { echo -e "\n  ${B}$1${D}"; sleep 0.3; }
ok()    { echo -e "  ${G}✓${D} $1"; }
warn()  { echo -e "  ${Y}!${D} $1"; }
fail()  { echo -e "  ${R}✗${D} $1"; }
info()  { echo -e "  ${DIM}·${D} $1"; }

# ── Quoting for generated files ──────────────────────────────────────────────

# One KEY='value' line for docker/.env. docker compose's env-file parser ends
# an unquoted value at " #" (an inline comment) and interpolates $ inside
# double quotes; a single-quoted value is taken literally. It can't contain a
# single quote itself, so such a value is refused rather than written wrong.
env_line() {
    local key=$1 value=$2
    if [[ "$value" == *"'"* ]]; then
        # stderr: stdout is the .env file being written.
        fail "${key} contains a single quote, which docker/.env can't hold literally" >&2
        exit 1
    fi
    printf "%s='%s'\n" "$key" "$value"
}

# A YAML single-quoted scalar ('' escapes a quote), so a value with spaces,
# colons or quotes stays one string.
yaml_single_quoted() {
    local value=$1
    printf "'%s'" "${value//\'/\'\'}"
}

secret_prompt() {
    local label=$1 var_name=$2
    echo -ne "  ${C}?${D} "
    # -s hides the input entirely (same UX as sudo / ssh / git credential).
    # It also swallows the user's Enter, so we print a newline ourselves.
    IFS= read -r -s -p "${label}> " _val
    echo ""
    printf -v "$var_name" '%s' "$_val"
}

spin() {
    local pid=$1 msg=$2
    local chars='|/-\'
    local i=0
    while kill -0 "$pid" 2>/dev/null; do
        printf "\r  ${DIM}%c${D} %s" "${chars:i++%4:1}" "$msg"
        sleep 0.1
    done
    local rc=0
    wait "$pid" || rc=$?
    printf "\r\033[K"
    return $rc
}

# ── Banner ───────────────────────────────────────────────────────────────────

show_banner() {
    echo ""
    echo -e "${G}"
    sed "s/{VERSION}/${VERSION}/" "${REPO_ROOT}/BRANDING"
    echo -e "${D}"
}

# ── TT URL ───────────────────────────────────────────────────────────────────

ask_tt_url() {
    local config_url="$1"
    local default_url="${config_url:-https://toptic.ai}"

    step "TopTic Instance"
    echo -ne "  ${C}?${D} "
    IFS= read -r -e -i "$default_url" -p "URL: " TT_URL_INPUT; echo ""
    TT_URL="${TT_URL_INPUT:-$default_url}"

    # Normalize: strip trailing slash, ensure /api/v1
    TT_URL="${TT_URL%/}"
    TT_URL="${TT_URL%/api/v1}"
    TT_URL="${TT_URL%/api}"
    TT_URL="${TT_URL}/api/v1"

    info "Using: ${B}${TT_URL}${D}"
}

# ── Config selection ──────────────────────────────────────────────────────────

# If a config path was passed as an argument, resolve it. Otherwise show an
# interactive picker listing all available configs.
#
# Sets: CONFIG_FILE (absolute path to channelmaster.yaml)

select_config() {
    local arg="${1:-}"

    # If arg was provided, resolve it directly
    if [ -n "$arg" ]; then
        if [ -f "$arg/channelmaster.yaml" ]; then
            CONFIG_FILE="$(cd "$(dirname "$arg/channelmaster.yaml")" && pwd)/channelmaster.yaml"
            return
        elif [ -f "$arg" ]; then
            CONFIG_FILE="$(cd "$(dirname "$arg")" && pwd)/$(basename "$arg")"
            return
        else
            fail "Config not found: $arg"
            exit 1
        fi
    fi

    # Interactive picker
    step "Select a configuration"
    echo ""

    local configs=()
    local i=1
    for d in "${REPO_ROOT}"/configs/*/; do
        [ -f "$d/channelmaster.yaml" ] || continue
        local name=$(basename "$d")
        local role_count=$(python3 -c "
import yaml
config = yaml.safe_load(open('${d}channelmaster.yaml'))
roles = config.get('roles', {})
n = len(roles)
print(f'{n} role' if n == 1 else f'{n} roles')
" 2>/dev/null || echo "?")
        local mode=$(python3 -c "
import yaml
config = yaml.safe_load(open('${d}channelmaster.yaml'))
roles = config.get('roles', {})
modes = set(r.get('mode', 'channels') for r in roles.values())
print(', '.join(sorted(modes)))
" 2>/dev/null || echo "?")
        configs+=("$d")
        printf "  ${C}%d)${D} %-22s %s, %s\n" "$i" "$name" "$role_count" "$mode"
        i=$((i + 1))
    done
    configs+=("custom")
    printf "  ${C}%d)${D} %-22s %s\n" "$i" "Custom path..." "enter a path manually"

    echo ""
    echo -ne "  ${C}?${D} "
    read -p "Enter number (or press enter for 1): " CHOICE
    CHOICE="${CHOICE:-1}"

    if [ "$CHOICE" -eq "$i" ] 2>/dev/null; then
        echo -ne "  ${C}?${D} "
        read -p "Config path: " CUSTOM_PATH
        if [ -f "$CUSTOM_PATH/channelmaster.yaml" ]; then
            CONFIG_FILE="$(cd "$(dirname "$CUSTOM_PATH/channelmaster.yaml")" && pwd)/channelmaster.yaml"
        elif [ -f "$CUSTOM_PATH" ]; then
            CONFIG_FILE="$(cd "$(dirname "$CUSTOM_PATH")" && pwd)/$(basename "$CUSTOM_PATH")"
        else
            fail "Config not found: $CUSTOM_PATH"
            exit 1
        fi
    elif [ "$CHOICE" -ge 1 ] && [ "$CHOICE" -lt "$i" ] 2>/dev/null; then
        local selected="${configs[$((CHOICE - 1))]}"
        CONFIG_FILE="$(cd "$selected" && pwd)/channelmaster.yaml"
    else
        fail "Invalid choice"
        exit 1
    fi

    local rel_path
    rel_path=$(python3 -c "import os; print(os.path.relpath('$(dirname "$CONFIG_FILE")', '$REPO_ROOT'))")
    ok "Using: ${rel_path}"
}

# ── Config parsing ───────────────────────────────────────────────────────────

# Globals set by parse_config:
#   CONFIG_DIR, CONFIG_FILE, TT_URL, ROLES, ROLE_COUNT, GIT_HOSTS, HOST_COUNT

parse_config() {
    local config_path="$1"

    if [ ! -f "$config_path" ]; then
        fail "Config not found: $config_path"
        exit 1
    fi

    CONFIG_FILE="$(cd "$(dirname "$config_path")" && pwd)/$(basename "$config_path")"
    CONFIG_DIR="$(dirname "$CONFIG_FILE")"

    # Read URL from config if present, otherwise ask interactively
    local config_url
    config_url=$(python3 -c "
import yaml
config = yaml.safe_load(open('${CONFIG_FILE}'))
print(config.get('tt', {}).get('url', ''))
" 2>/dev/null || true)

    ask_tt_url "$config_url"

    ROLES=$(python3 -c "
import yaml
config = yaml.safe_load(open('${CONFIG_FILE}'))
roles = config.get('roles', {})
for name in roles.keys():
    print(name)
")

    GIT_HOSTS=$(python3 -c "
import yaml, re
config = yaml.safe_load(open('${CONFIG_FILE}'))
roles = config.get('roles', {})
hosts = set()
for role in roles.values():
    for repo in role.get('repos', []):
        match = re.search(r'@([^:/]+)[:/]', repo.get('url', ''))
        if match: hosts.add(match.group(1))
        match2 = re.search(r'https?://([^/]+)', repo.get('url', ''))
        if match2: hosts.add(match2.group(1))
for h in sorted(hosts): print(h)
")

    ROLE_COUNT=$(echo "$ROLES" | wc -l)
    HOST_COUNT=$(echo "$GIT_HOSTS" | wc -w)

    local role_label="role"; [ "$ROLE_COUNT" -ne 1 ] && role_label="roles"
    local host_label="git host"; [ "$HOST_COUNT" -ne 1 ] && host_label="git hosts"
    local rel_config
    rel_config=$(python3 -c "import os; print(os.path.relpath('${CONFIG_DIR}', '$REPO_ROOT'))")

    info "${B}${ROLE_COUNT}${D}${DIM} ${role_label}, ${D}${B}${HOST_COUNT}${D}${DIM} ${host_label}${D}"
    info "Config: ${B}${rel_config}${D}"
}

# ── Profile resolution ───────────────────────────────────────────────────────

# Global: PROFILE — resolved once per deploy.
# Precedence: TTCM_PROFILE env (e.g. from `ttcm --profile NAME`) >
#             yaml `profile:` top-level field >
#             basename(CONFIG_DIR).
resolve_profile() {
    if [ -n "${PROFILE:-}" ]; then
        return
    fi
    if [ -n "${TTCM_PROFILE:-}" ]; then
        PROFILE="$TTCM_PROFILE"
        return
    fi
    local yaml_profile
    yaml_profile=$(python3 -c "
import yaml
try:
    c = yaml.safe_load(open('${CONFIG_FILE}'))
    print(c.get('profile', '') or '')
except Exception:
    pass
" 2>/dev/null || true)
    if [ -n "$yaml_profile" ]; then
        PROFILE="$yaml_profile"
    else
        PROFILE="$(basename "$CONFIG_DIR")"
    fi
    _validate_profile "$PROFILE"
}

# Reject profile names that would break downstream naming rules:
# docker compose projects must be lowercase alnum + `_-`; k8s resource
# names must be lowercase alnum + `-` starting with alnum. Intersection
# enforced here so misconfigured profiles fail at deploy time, not mid-apply.
_validate_profile() {
    local p="$1"
    if [[ ! "$p" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
        fail "Invalid profile '${p}'"
        info "Profiles must be lowercase letters, digits, hyphens only, starting with alnum."
        info "Set an explicit --profile flag or rename your config folder."
        exit 1
    fi
}

# ── Token collection ─────────────────────────────────────────────────────────

# Globals:
#   TOKENS[role]          → token value
#   TOKEN_SOURCE[role]    → "env" | "store" | "prompt" | "store-refresh" | "bao"
#   STORED_TOKENS[role]   → token from ~/.config/ttcm/tokens.yaml for PROFILE
#   PROMPTED_ROLES[]      → roles whose tokens came from an interactive prompt
declare -A TOKENS
declare -A TOKEN_SOURCE
declare -A STORED_TOKENS
declare -a PROMPTED_ROLES=()

# Read stored tokens for the current PROFILE into STORED_TOKENS[].
load_stored_tokens() {
    STORED_TOKENS=()
    local role token
    while IFS='=' read -r role token; do
        [ -n "$role" ] && STORED_TOKENS[$role]="$token"
    done < <(python3 -m channelmaster.user_store get-tokens "$PROFILE" 2>/dev/null || true)
}

# Single yes/no question covering the whole stored set. Defaults to Y.
# If user says n, STORED_TOKENS is cleared so the lookup chain skips it.
_ask_use_stored_tokens() {
    if [ "${#STORED_TOKENS[@]}" -eq 0 ]; then
        return
    fi
    local roles_pretty
    roles_pretty=$(IFS=', '; echo "${!STORED_TOKENS[*]}")
    info "Found ${#STORED_TOKENS[@]} stored token(s) for profile '${PROFILE}' (${roles_pretty})."
    local answer=y
    echo -ne "  ${C}?${D} Use them? [Y/n]: "
    read -r answer || true
    answer="${answer:-y}"
    if [[ "${answer,,}" == "n" ]]; then
        STORED_TOKENS=()
        info "Stored tokens ignored for this run."
    fi
}

# Resolve a single role's token. Env → store → prompt.
_resolve_single_token() {
    local role="$1"
    local env_key="TT_TOKEN_$(echo "$role" | tr '[:lower:]-' '[:upper:]_')"
    local token="${!env_key:-}"
    if [ -n "$token" ]; then
        TOKENS[$role]="$token"
        TOKEN_SOURCE[$role]="env"
        ok "$role (from \$$env_key)"
        return 0
    fi
    if [ -n "${STORED_TOKENS[$role]:-}" ]; then
        TOKENS[$role]="${STORED_TOKENS[$role]}"
        TOKEN_SOURCE[$role]="store"
        ok "$role (from ~/.config/ttcm/tokens.yaml)"
        return 0
    fi
    warn "Missing token for ${B}${role}${D}"
    info "Set ${env_key}=tt_live_... or paste it now:"
    secret_prompt "token for $role" token
    if [ -n "$token" ]; then
        TOKENS[$role]="$token"
        TOKEN_SOURCE[$role]="prompt"
        PROMPTED_ROLES+=("$role")
        ok "$role"
        return 0
    fi
    fail "$role — skipped (no token)"
    return 1
}

collect_tokens_from_env() {
    step "Agent Tokens"
    resolve_profile
    load_stored_tokens
    _ask_use_stored_tokens
    for ROLE in $ROLES; do
        _resolve_single_token "$ROLE" || true
    done
}

# ── OpenBao commands in the pod ──────────────────────────────────────────────

# OpenBao's default listener port, used when the service lookup found none.
OPENBAO_DEFAULT_PORT=8200

# Shell prelude run in the OpenBao pod: takes the root token off the first
# line of stdin. Arguments of `kubectl exec` (and of whatever it runs in the
# pod) are visible to every user in `ps` on the host and in the pod, so the
# token never goes on a command line. `read` stops at the newline, so the
# rest of stdin is left for the command that follows.
_BAO_TOKEN_FROM_STDIN='IFS= read -r BAO_TOKEN && export BAO_TOKEN'

# Address of OpenBao as seen from inside its own pod.
bao_local_addr() {
    echo "http://127.0.0.1:${EXISTING_BAO_PORT:-${OPENBAO_DEFAULT_PORT}}"
}

# Run a shell script in the OpenBao pod with BAO_ADDR and BAO_TOKEN set.
# Further arguments become the script's $0, $1, ... Whatever is piped into
# bao_pod_sh follows the token line and is the script's stdin.
# Caller must set: BAO_NS, BAO_POD, BAO_ROOT_TOKEN, EXISTING_BAO_PORT
bao_pod_sh() {
    local script=$1
    shift
    { printf '%s\n' "$BAO_ROOT_TOKEN"; cat; } | \
        kubectl -n "$BAO_NS" exec -i "$BAO_POD" -- \
            env "BAO_ADDR=$(bao_local_addr)" sh -c "${_BAO_TOKEN_FROM_STDIN} && ${script}" "$@"
}

# Run a bao CLI command in the pod that reads nothing from stdin.
# `</dev/null` keeps bao_pod_sh's `cat` from waiting on the terminal.
bao_exec() {
    bao_exec_stdin "$@" </dev/null
}

# Run a bao CLI command in the pod that reads a value from stdin
# (`kv put key=-`, `policy write name -`): pipe the value into it.
bao_exec_stdin() {
    bao_pod_sh 'exec "$0" "$@"' "$BAO_BIN" "$@"
}

# Fetch tokens from an existing OpenBao instance into TOKENS[$ROLE].
# Caller must set: BAO_NS, BAO_POD, BAO_BIN, BAO_ROOT_TOKEN, EXISTING_BAO_PORT
#
# For any role missing from Bao, falls back through env → user store → prompt.
collect_tokens_from_bao() {
    step "Agent Tokens (from OpenBao)"
    resolve_profile
    load_stored_tokens

    local missing=0

    for ROLE in $ROLES; do
        local token
        token=$(bao_exec kv get -field=tt_token "secret/channelmaster/${PROFILE}/agents/${ROLE}" 2>/dev/null || true)
        if [ -n "$token" ]; then
            TOKENS[$ROLE]="$token"
            TOKEN_SOURCE[$ROLE]="bao"
            ok "$ROLE (from OpenBao)"
        else
            warn "$ROLE — not in OpenBao"
            missing=1
        fi
    done

    if [ "$missing" -eq 1 ]; then
        info "Some roles missing — falling back to env / user store / prompt"
        _ask_use_stored_tokens
        for ROLE in $ROLES; do
            if [ -z "${TOKENS[$ROLE]:-}" ]; then
                _resolve_single_token "$ROLE" || true
            fi
        done
    fi
}

# Called after verify_agent_identity succeeds. Silently saves any tokens
# that failed verify from the user store (and were re-prompted back), then
# asks a single question about tokens that were newly prompted this run.
offer_save_prompted_tokens() {
    # 1. Auto-save refreshed tokens (user already opted into storage).
    local refresh_input=""
    local role
    for role in "${!TOKEN_SOURCE[@]}"; do
        if [ "${TOKEN_SOURCE[$role]}" = "store-refresh" ]; then
            refresh_input+="${role}=${TOKENS[$role]}"$'\n'
        fi
    done
    if [ -n "$refresh_input" ]; then
        printf '%s' "$refresh_input" | \
            python3 -m channelmaster.user_store save-tokens "$PROFILE" 2>/dev/null
        ok "Refreshed stale token(s) in user store"
    fi

    # 2. Offer to save newly-prompted tokens (one question for the batch).
    if [ "${#PROMPTED_ROLES[@]}" -eq 0 ]; then
        return
    fi
    local count="${#PROMPTED_ROLES[@]}"
    local role_list
    role_list=$(IFS=', '; echo "${PROMPTED_ROLES[*]}")
    echo ""
    info "${count} new token(s) entered this run (${role_list})."
    echo -ne "  ${C}?${D} Save to profile '${PROFILE}' in ~/.config/ttcm/tokens.yaml? [y/N]: "
    local answer=n
    read -r answer || true
    answer="${answer:-n}"
    if [[ "${answer,,}" != "y" ]]; then
        return
    fi
    local input=""
    for role in "${PROMPTED_ROLES[@]}"; do
        input+="${role}=${TOKENS[$role]}"$'\n'
    done
    printf '%s' "$input" | python3 -m channelmaster.user_store save-tokens "$PROFILE"
    ok "Saved to ~/.config/ttcm/tokens.yaml"
}

# ── Agent identity verification ──────────────────────────────────────────────

# Globals: USERNAMES associative array (role_name → tt_username)
declare -A USERNAMES

verify_agent_identity() {
    step "Agent Identity"
    info "Verifying each token against ${B}${TT_URL}${D}"

    for ROLE in $ROLES; do
        while true; do
            local token="${TOKENS[$ROLE]:-}"
            if [ -z "$token" ]; then
                fail "$ROLE — no token"
                secret_prompt "token for $ROLE" token
                if [ -z "$token" ]; then
                    fail "$ROLE — aborted"
                    exit 1
                fi
                TOKENS[$ROLE]="$token"
                continue
            fi

            # Trim whitespace from token
            token=$(echo "$token" | tr -d '[:space:]')

            local me_response
            # The header comes on stdin (-H @-): curl's argv is readable by
            # every process on the host. printf is a builtin, so no argv either.
            me_response=$(printf 'Authorization: Bearer %s\n' "$token" \
                | curl -s -m 10 -H @- "${TT_URL}/me/" 2>/dev/null || true)

            if [ -z "$me_response" ]; then
                fail "$ROLE — could not reach ${TT_URL}/me/"
                exit 1
            fi

            local username display_name
            username=$(echo "$me_response" | python3 -c "
import json, sys
try:
    d = json.load(sys.stdin).get('data', {})
    print(d.get('username', ''))
except: print('')
" 2>/dev/null)
            display_name=$(echo "$me_response" | python3 -c "
import json, sys
try:
    d = json.load(sys.stdin).get('data', {})
    print(d.get('display_name', d.get('username', '')))
except: print('')
" 2>/dev/null)

            if [ -z "$username" ]; then
                fail "$ROLE — token is invalid (could not resolve identity)"
                info "Paste a new token or Ctrl+C to abort:"
                secret_prompt "token for $ROLE" token
                if [ -z "$token" ]; then
                    fail "$ROLE — aborted"
                    exit 1
                fi
                TOKENS[$ROLE]="$token"
                # Classify the new token. If the stale one was from the user
                # store, auto-refresh silently. If it was from env or bao,
                # the user pasted a correction — don't nag about saving to
                # the user store (they chose those backends deliberately).
                # Only the pure-prompt path adds to PROMPTED_ROLES, and only
                # on the first append so retries don't duplicate.
                case "${TOKEN_SOURCE[$ROLE]:-}" in
                    store)
                        TOKEN_SOURCE[$ROLE]="store-refresh" ;;
                    prompt|store-refresh)
                        : ;;  # already flagged; no-op on additional retries
                    env|bao)
                        : ;;  # keep original source; user has another storage path
                    *)
                        TOKEN_SOURCE[$ROLE]="prompt"
                        PROMPTED_ROLES+=("$ROLE") ;;
                esac
                continue
            fi

            USERNAMES[$ROLE]="$username"
            ok "Role ${B}${ROLE}${D} → ${G}${username}${D} (${display_name})"
            break
        done
    done
}

# ── SSH deploy keys ──────────────────────────────────────────────────────────

setup_ssh_keys() {
    local output_dir="$1"

    step "SSH Deploy Keys"

    # Both files are created even with no git repos: k8s.sh always lists them in
    # the git-ssh-keys secret, which the Deployment mounts as required, and
    # kustomize stops on a listed file that doesn't exist.
    > "${output_dir}/known_hosts"
    > "${output_dir}/ssh_config"

    if [ -z "$GIT_HOSTS" ]; then
        info "No git repos configured — skipping SSH setup"
        return
    fi

    local KEY="${output_dir}/id_ed25519"
    local NEED_KEY=false

    for HOST in $GIT_HOSTS; do
        ssh-keyscan "$HOST" >> "${output_dir}/known_hosts" 2>/dev/null || true
    done

    if [ -f "$KEY" ]; then
        ok "SSH key exists"
    else
        ssh-keygen -t ed25519 -C "channelmaster-agent" -f "$KEY" -N "" -q
        NEED_KEY=true
        echo ""
        warn "New SSH deploy key generated"
        for HOST in $GIT_HOSTS; do
            info "Add to: ${HOST} > Settings > Repository > Deploy Keys"
        done
        echo ""
        echo -e "  ${DIM}┌── public key ──────────────────────┐${D}"
        sed 's/^/  │ /' "${KEY}.pub"
        echo -e "  ${DIM}└───────────────────────────────────┘${D}"
        echo ""
        rm -f "${KEY}.pub"
    fi

    for HOST in $GIT_HOSTS; do
        printf "Host %s\n    IdentityFile /home/claude/.ssh/id_ed25519\n    StrictHostKeyChecking accept-new\n\n" "$HOST" >> "${output_dir}/ssh_config"
    done

    if [ "$NEED_KEY" = true ]; then
        echo -ne "  ${C}?${D} "
        read -p "press [enter] when keys are added to git hosts..."

        step "SSH Test"
        for HOST in $GIT_HOSTS; do
            info "Testing ${HOST}..."
            local SSH_RESULT
            SSH_RESULT=$(ssh -F "${output_dir}/ssh_config" -i "$KEY" -o ConnectTimeout=10 -o ConnectionAttempts=1 -T "git@${HOST}" 2>&1 || true)
            if echo "$SSH_RESULT" | grep -qi "welcome\|successfully\|authenticated"; then
                ok "${HOST}"
            elif echo "$SSH_RESULT" | grep -qi "denied\|permission"; then
                fail "Auth failed — key not recognized by ${HOST}"
                echo -ne "  ${C}?${D} "
                read -p "Continue anyway? [y/N]: " CONT
                [[ "${CONT:-N}" != "y" ]] && exit 1
            elif echo "$SSH_RESULT" | grep -qi "timed out\|refused"; then
                fail "${HOST} unreachable"
            else
                warn "Unexpected: ${SSH_RESULT}"
            fi
        done
    fi
}

# ── Docker build ─────────────────────────────────────────────────────────────

build_docker_image() {
    local tag="${1:-tt-channelmaster:latest}"

    # Build-provenance args from the repo, so the image carries the commit
    # and VERSION it was built from as OCI labels + /app/BUILD_INFO (see the
    # end of docker/Dockerfile) instead of leaving them to be guessed later.
    local git_sha git_short_sha version build_time
    git_sha=$(git -C "${REPO_ROOT}" rev-parse HEAD 2>/dev/null || echo unknown)
    git_short_sha=$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || echo unknown)
    if [[ -f "${REPO_ROOT}/VERSION" ]]; then
        version=$(tr -d '[:space:]' < "${REPO_ROOT}/VERSION")
    else
        version=unknown
    fi
    build_time=$(date -u +%Y-%m-%dT%H:%M:%SZ)

    step "Build Docker Image"
    info "Building ${tag} (sha=${git_short_sha}, version=${version})..."
    if docker build \
        --build-arg "GIT_SHA=${git_sha}" \
        --build-arg "GIT_SHORT_SHA=${git_short_sha}" \
        --build-arg "VERSION=${version}" \
        --build-arg "BUILD_TIME=${build_time}" \
        -t "$tag" \
        -f "${REPO_ROOT}/docker/Dockerfile" "${REPO_ROOT}" -q 2>/dev/null & spin $! "docker build..."; then
        ok "Image built: ${tag}"
    else
        fail "Docker build failed"
        exit 1
    fi
}

# After `docker compose up`: check that the service's container runs the image
# that was just built, by image id. "Deploy complete" once came after a
# redeploy that had restarted the previous image (Compose resolved another
# tag than the one built), which looked as if the new version changed nothing.
# Run from the compose file's directory with COMPOSE_PROJECT_NAME set.
# Returns 1 and says what runs instead when the ids differ or can't be read.
verify_container_runs_image() {
    local tag="$1" service="$2"
    local built_id container running_id
    built_id=$(docker image inspect "$tag" --format '{{.Id}}' 2>/dev/null || true)
    container=$(docker compose ps -q "$service" 2>/dev/null || true)
    if [ -z "$built_id" ] || [ -z "$container" ]; then
        fail "Can't check the deploy: image ${tag} or the ${service} container was not found"
        return 1
    fi
    running_id=$(docker inspect "$container" --format '{{.Image}}' 2>/dev/null || true)
    if [ "$running_id" != "$built_id" ]; then
        fail "The ${service} container does NOT run the image just built"
        info "built:   ${tag} ${built_id}"
        info "running: ${running_id:-unknown}"
        info "The previous code is still running. Check the service's image: in docker/docker-compose.yml"
        return 1
    fi
    ok "Container runs the image just built (${built_id:0:19})"
}

# ── Extension files ──────────────────────────────────────────────────────────

# On k3s only the resolved channelmaster.yaml reaches the pod, so the files the
# roles list under skills, plugins and mcp_servers travel packed in this
# archive, shipped as a ConfigMap and unpacked by docker/extensions.sh. Must
# match EXTENSIONS_ARCHIVE_NAME in channelmaster/extension_bundle.py, which
# writes it.
EXTENSIONS_ARCHIVE_NAME="extensions.tar.gz"

# Run the packer with the given arguments (see channelmaster/extension_bundle.py
# for its two forms). Paths must be absolute: the packer runs from REPO_ROOT.
# When it refuses the config, prints its error and returns 1.
_run_extension_packer() {
    local output

    if ! output=$(cd "$REPO_ROOT" && python3 -m channelmaster.extension_bundle "$@" 2>&1); then
        fail "Extension files: ${output#error: }"
        return 1
    fi
}

# Pack the extension files of the config in <config_dir> into
# <overlay_dir>/extensions.tar.gz, or leave no archive there when the roles
# reference none; deploy/k8s.sh then ships an empty ConfigMap. Returns 1 when
# a listed file is missing or leaves the config folder, when a link in the
# tree dangles or leads outside it, when the tree holds a special file, or
# when the archive is too large for a ConfigMap.
prepare_extension_bundle() {
    local config_dir=$1 overlay_dir=$2
    local archive="${overlay_dir}/${EXTENSIONS_ARCHIVE_NAME}"

    # The overlay folder outlives deploys, and the packer leaves the archive
    # alone when it refuses the config. Removed first, the overlay never holds
    # an archive this run did not write, with extensions the config may no
    # longer list.
    rm -f "$archive"
    _run_extension_packer "$config_dir" "$archive" || return 1
    if [ -f "$archive" ]; then
        ok "Extension files packed ($(wc -c < "$archive") bytes)"
    else
        info "No extension files to ship"
    fi
}

# Check that every file the roles of the config in <config_dir> list exists and
# stays inside the config folder, and write nothing. Docker mounts the folder
# as it is, so the rules only the k3s archive needs (links, special files,
# size) do not apply: a virtualenv under mcp/ works through the bind mount.
# Returns 1 when a listed file breaks a rule.
check_extensions() {
    local config_dir=$1

    _run_extension_packer --check "$config_dir" || return 1
    ok "Extension files checked"
}

