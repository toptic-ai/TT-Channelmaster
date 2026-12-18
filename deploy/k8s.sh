#!/bin/bash
# TT-Channelmaster — Kubernetes (k3s) deploy
#
# Usage:
#   bash deploy/k8s.sh
#   bash deploy/k8s.sh configs/development-team
#
# What it does:
#   1. Reads your config folder + prompts for TT URL, packs the roles'
#      skills, plugins and MCP scripts
#   2. Sets up secret management (OpenBao or plain env vars)
#   3. Collects API tokens (from env, interactively, or OpenBao)
#   4. Verifies each token against TT (GET /me/)
#   5. Sets up SSH keys if repos are configured
#   6. Builds Docker image and imports to k3s
#   7. Generates kustomize overlay and deploys via kubectl apply
#   8. Stores secrets in OpenBao (if selected)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "${SCRIPT_DIR}/common.sh"

NAMESPACE="channelmaster"
K8S_DIR="${REPO_ROOT}/k8s"
MCP_SRC="${REPO_ROOT}/toptic_mcp"

# ── Go ───────────────────────────────────────────────────────────────────────

show_banner
info "Target: ${B}Kubernetes (k3s)${D}"

select_config "${1:-}"
parse_config "$CONFIG_FILE"
resolve_profile

# Each deployment gets its own overlay folder keyed by profile. The resources
# all land in the `channelmaster` namespace but with a per-profile name prefix
# (devteam-channelmaster, research-channelmaster, etc.) so multiple deployments
# coexist without collisions.
OVERLAY_DIR="${K8S_DIR}/overlays/${PROFILE}"
info "Overlay: ${B}k8s/overlays/${PROFILE}${D}"
mkdir -p "$OVERLAY_DIR"

# ── Extension files ──────────────────────────────────────────────────────────

# Packed into the overlay here, before any prompt, build or import, so a role
# that lists a missing skill, plugin or MCP script stops the deploy at once.
# The archive goes into the channelmaster-extensions ConfigMap below, which
# stays empty when there is nothing to ship.
step "Extension Files"
prepare_extension_bundle "$CONFIG_DIR" "$OVERLAY_DIR" || exit 1

# ── Secret management (OpenBao or env) ───────────────────────────────────────

USE_EXISTING_BAO=false
OPENBAO_ADDR=""
BAO_ROOT_TOKEN=""
BAO_NS=""
BAO_POD=""
BAO_BIN="bao"
EXISTING_BAO_PORT=""
# Drives the auth block injected into the resolved overlay yaml.
# `openbao` when the pod should fetch tokens from vault at runtime;
# `env` when tokens flow through env vars on the Deployment.
AUTH_MODE="env"

step "Secret Management"

EXISTING_BAO_LINE=$(kubectl get svc --all-namespaces --no-headers 2>/dev/null | grep openbao | grep -v "^${NAMESPACE} " | head -1 || true)
EXISTING_BAO_NS=$(echo "$EXISTING_BAO_LINE" | awk '{print $1}')
EXISTING_BAO_PORT=$(echo "$EXISTING_BAO_LINE" | grep -oP '\d+(?=/TCP)' | head -1 || true)

if [ -n "$EXISTING_BAO_NS" ]; then
    info "Found OpenBao in namespace: ${B}${EXISTING_BAO_NS}${D} (port ${EXISTING_BAO_PORT:-${OPENBAO_DEFAULT_PORT}})"
    echo ""
    echo -e "  1) Use existing OpenBao"
    echo -e "  2) Env vars (no encryption)"
    echo ""
    echo -ne "  ${C}?${D} "
    read -p "Enter number (or press enter for 1): " BAO_CHOICE
    case "${BAO_CHOICE:-1}" in
        1)
            OPENBAO_ADDR="http://openbao.${EXISTING_BAO_NS}.svc.cluster.local:${EXISTING_BAO_PORT:-${OPENBAO_DEFAULT_PORT}}"
            USE_EXISTING_BAO=true
            AUTH_MODE="openbao"
            BAO_BIN=$(kubectl -n "$EXISTING_BAO_NS" exec openbao-0 -- sh -c "which bao 2>/dev/null || which openbao 2>/dev/null" 2>/dev/null || echo "bao")
            BAO_BIN=$(basename "$BAO_BIN")
            BAO_POD="openbao-0"
            BAO_NS="$EXISTING_BAO_NS"
            secret_prompt "root token" BAO_ROOT_TOKEN
            if bao_exec token lookup >/dev/null 2>&1; then
                ok "Connected to OpenBao in ${EXISTING_BAO_NS}"
            else
                fail "Could not authenticate — check root token"
                echo -ne "  ${C}?${D} "
                read -p "Continue with env vars instead? [Y/n]: " FALLBACK
                if [[ "${FALLBACK:-Y}" != "n" ]]; then
                    USE_EXISTING_BAO=false
                    AUTH_MODE="env"
                    ok "Falling back to env vars"
                else
                    exit 1
                fi
            fi ;;
        *)
            ok "Using env vars" ;;
    esac
else
    info "No OpenBao found in cluster — using env vars"
fi

# ── Tokens ───────────────────────────────────────────────────────────────────

if [ "${USE_EXISTING_BAO}" = "true" ]; then
    collect_tokens_from_bao
else
    collect_tokens_from_env
fi

# Tokens stay in bash `TOKENS[]` only — never written to disk. Env mode
# pipes them into a Secret manifest at apply time; OpenBao mode pipes
# them into `bao kv put` below.

# ── Identity verification ────────────────────────────────────────────────────

verify_agent_identity
offer_save_prompted_tokens

# ── SSH keys ─────────────────────────────────────────────────────────────────

# Restore SSH key from OpenBao if available
if [ "${USE_EXISTING_BAO}" = "true" ] && [ ! -f "${OVERLAY_DIR}/id_ed25519" ] && [ -n "${BAO_ROOT_TOKEN:-}" ]; then
    STORED_KEY=$(bao_exec kv get -field=key_b64 "secret/channelmaster/${PROFILE}/ssh/deploy_key" 2>/dev/null || true)
    if [ -n "$STORED_KEY" ]; then
        echo "$STORED_KEY" | base64 -d > "${OVERLAY_DIR}/id_ed25519"
        chmod 600 "${OVERLAY_DIR}/id_ed25519"
        ok "SSH key restored from OpenBao"
    fi
fi

setup_ssh_keys "$OVERLAY_DIR"

# ── Build + import to k3s ────────────────────────────────────────────────────

build_docker_image "tt-channelmaster:latest"

info "Importing to k3s (sudo may ask for your password here)..."
# Don't swallow errors — if import fails, we'll keep deploying with a stale
# image and the pod will silently run old code. The output is a single line
# per image ("unpacking ..."), small enough to keep visible.
if ! docker save tt-channelmaster:latest | sudo k3s ctr images import - ; then
    fail "k3s image import failed"
    exit 1
fi
ok "Imported to k3s"

# ── Copy config + MCP to overlay ─────────────────────────────────────────────

step "Prepare Overlay"

cp "${MCP_SRC}/server.py" "${OVERLAY_DIR}/server.py"
cp "${MCP_SRC}/client.py" "${OVERLAY_DIR}/client.py"
[ -f "${MCP_SRC}/channel.py" ] && cp "${MCP_SRC}/channel.py" "${OVERLAY_DIR}/channel.py"
ok "MCP server files copied"

# Resolve the config: inline role_file + include_files, inject TT URL + auth.
#
# auth is injected here (not read from the user's yaml) because the choice
# of backend is a deploy-time infrastructure decision — the user's config
# describes roles, not how their tokens are stored. The profile-scoped
# vault paths + k8s-auth role name follow the convention deploy/k8s.sh
# already uses when writing tokens to vault further down.
python3 -c "
import yaml, os
config_dir = '${CONFIG_DIR}'
profile = '${PROFILE}'
auth_mode = '${AUTH_MODE}'
with open(os.path.join(config_dir, 'channelmaster.yaml')) as f:
    config = yaml.safe_load(f)

# Inject TT URL (collected interactively, not stored in config)
config.setdefault('tt', {})['url'] = '${TT_URL}'

# Inject auth block — deploy-time decision.
if auth_mode == 'openbao':
    config['auth'] = {
        'mode': 'openbao',
        'openbao': {
            'auth_method': 'kubernetes',
            'role': f'channelmaster-{profile}',
            'path_template': f'channelmaster/{profile}/agents/{{agent_name}}',
        },
    }
else:
    config['auth'] = {'mode': 'env'}

roles = config.get('roles', {})
for name, role in roles.items():
    role_file = role.pop('role_file', None)
    if role_file:
        path = os.path.join(config_dir, role_file)
        if os.path.exists(path):
            with open(path) as f:
                role['role'] = f.read()
    include_files = role.pop('include_files', [])
    if include_files:
        included = []
        for inc in include_files:
            path = os.path.join(config_dir, inc)
            if os.path.exists(path):
                with open(path) as f:
                    included.append(f.read())
        if included:
            role['_included_content'] = included
    # Bake heartbeat prompt content. The ConfigMap only carries
    # channelmaster.yaml, not prompts/*, so prompt_file paths inside the
    # container don't resolve. Mirror the role_file inlining above:
    # leave prompt_file in place for reference, but stash the content as
    # _prompt_content so config.py can skip the disk check at startup.
    heartbeat = role.get('heartbeat')
    if isinstance(heartbeat, list):
        for entry in heartbeat:
            prompt_file = entry.get('prompt_file') if isinstance(entry, dict) else None
            if not prompt_file:
                continue
            path = os.path.join(config_dir, prompt_file)
            if os.path.exists(path):
                with open(path) as f:
                    entry['_prompt_content'] = f.read()

with open('${OVERLAY_DIR}/channelmaster.yaml', 'w') as f:
    yaml.dump(config, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
"
ok "Config resolved (role files inlined)"

# Generate kustomization.yaml
#
# agent-tokens is NOT a kustomize secretGenerator: we create it via
# stdin-piped manifest in the Deploy step below so tokens never touch
# disk. SSH keys stay file-based because the pod needs them as files at
# /home/claude/.ssh/ — the entrypoint copies them out of the mounted Secret.
SSH_FILES="      - known_hosts\n      - ssh_config\n"
for f in "${OVERLAY_DIR}"/id_ed25519*; do
    [ -f "$f" ] && [[ ! "$f" == *.pub ]] && SSH_FILES="${SSH_FILES}      - $(basename "$f")\n"
done

# The overlay MUST replace the base's channelmaster-config entirely. The
# base ships a placeholder so `kubectl apply -k base/` works in isolation,
# but any real deploy needs the resolved user config (role_file inlined,
# TT URL injected) that we wrote to ${OVERLAY_DIR}/channelmaster.yaml.
#
# Plain env settings for the container ride along as literals of the same
# ConfigMap; the Deployment reads each one as an optional configMapKeyRef.
# Values are YAML single-quoted (yaml_single_quoted in common.sh).
CONFIG_LITERAL_ITEMS=""
if [ -n "$OPENBAO_ADDR" ]; then
    CONFIG_LITERAL_ITEMS+="      - $(yaml_single_quoted "OPENBAO_ADDR=${OPENBAO_ADDR}")
"
fi
for var in ${GIT_IDENTITY_VARS}; do
    if [ -n "${!var:-}" ]; then
        CONFIG_LITERAL_ITEMS+="      - $(yaml_single_quoted "${var}=${!var}")
"
    fi
done
CONFIG_LITERALS=""
if [ -n "$CONFIG_LITERAL_ITEMS" ]; then
    CONFIG_LITERALS="    literals:
${CONFIG_LITERAL_ITEMS}"
fi

MCP_FILES="      - server.py\n      - client.py\n"
[ -f "${OVERLAY_DIR}/channel.py" ] && MCP_FILES="${MCP_FILES}      - channel.py\n"

# Generated on every deploy, holding the archive when prepare_extension_bundle
# packed one and nothing otherwise. So the Deployment's volume always names
# this profile's ConfigMap, never the unprefixed one every profile in the
# namespace would share; `kubectl apply` empties one an earlier deploy filled;
# and teardown with `kubectl delete -k` removes it. kustomize stores the
# archive, which is not UTF-8, under binaryData.
EXTENSIONS_FILES=""
if [ -f "${OVERLAY_DIR}/${EXTENSIONS_ARCHIVE_NAME}" ]; then
    EXTENSIONS_FILES="    files:
      - ${EXTENSIONS_ARCHIVE_NAME}
"
fi
EXTENSIONS_CONFIGMAP="  - name: channelmaster-extensions
${EXTENSIONS_FILES}"

cat > "${OVERLAY_DIR}/kustomization.yaml" << KUSTEOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization

# Per-profile overlay. namePrefix isolates this deployment from other
# profiles sharing the channelmaster namespace (devteam-channelmaster,
# research-channelmaster, etc.). The instance label tags everything with
# the profile name for easy label-based queries and selective teardown.
resources:
  - ../../base

namespace: channelmaster
namePrefix: ${PROFILE}-

labels:
  - pairs:
      app.kubernetes.io/instance: ${PROFILE}
    includeSelectors: true

secretGenerator:
  - name: git-ssh-keys
    files:
$(echo -e "$SSH_FILES")
configMapGenerator:
  - name: channelmaster-config
    behavior: replace
    files:
      - channelmaster.yaml
${CONFIG_LITERALS}  - name: toptic-mcp
    files:
$(echo -e "$MCP_FILES")
${EXTENSIONS_CONFIGMAP}generatorOptions:
  disableNameSuffixHash: true
KUSTEOF
ok "Generated kustomization.yaml"

# ── Deploy ───────────────────────────────────────────────────────────────────

step "Deploy"

# Ensure the namespace exists. Owned separately from the overlay so
# `kubectl delete -k k8s/overlays/<profile>/` on teardown doesn't cascade
# into the namespace and wipe sibling deployments or unrelated resources.
kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | \
    kubectl apply -f - >/dev/null

# Ensure git-credentials secret exists (even if empty).
if ! kubectl -n "$NAMESPACE" get secret git-credentials >/dev/null 2>&1; then
    kubectl -n "$NAMESPACE" create secret generic git-credentials \
        --from-literal=placeholder=none \
        --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    info "Created empty git-credentials secret"
fi

# Env-mode: apply agent-tokens Secret via kubectl's env-file stdin input.
# kubectl owns the yaml generation + escaping; tokens flow bash → stdin →
# kubectl → etcd, never on disk. Deployment's `envFrom: secretRef:
# agent-tokens` (resolved to `<profile>-agent-tokens` by namePrefix) picks
# them up on rollout. OpenBao mode skips — the pod fetches at runtime.
if [ "$AUTH_MODE" = "env" ]; then
    {
        for ROLE in $ROLES; do
            token="${TOKENS[$ROLE]:-}"
            [ -z "$token" ] && continue
            env_key="TT_TOKEN_$(echo "$ROLE" | tr '[:lower:]-' '[:upper:]_')"
            echo "${env_key}=${token}"
        done
    } | kubectl -n "$NAMESPACE" create secret generic "${PROFILE}-agent-tokens" \
            --from-env-file=/dev/stdin \
            --dry-run=client -o yaml \
        | kubectl apply -f - >/dev/null
    # Label for consistency with kustomize-generated resources (lets
    # `kubectl ... -l app.kubernetes.io/instance=<profile>` find this too).
    kubectl -n "$NAMESPACE" label secret "${PROFILE}-agent-tokens" \
        "app.kubernetes.io/instance=${PROFILE}" --overwrite >/dev/null
    ok "Applied ${PROFILE}-agent-tokens Secret (env-mode)"
else
    # OpenBao-mode: clean up any stale env-mode Secret so the pod can't
    # accidentally use old token values from a prior env-mode deploy.
    kubectl -n "$NAMESPACE" delete secret "${PROFILE}-agent-tokens" --ignore-not-found >/dev/null 2>&1
fi

kubectl apply -k "${OVERLAY_DIR}" -o name | while read -r line; do ok "$line"; done

# Force a rollout even when the Deployment spec is unchanged, so a
# freshly-imported image (same `:latest` tag, different digest) actually
# replaces the running pod — kubectl apply alone sees no spec drift.
kubectl -n "$NAMESPACE" rollout restart "deployment/${PROFILE}-channelmaster" >/dev/null
kubectl -n "$NAMESPACE" rollout status "deployment/${PROFILE}-channelmaster" --timeout=120s 2>&1 | while read -r line; do info "$line"; done

# ── Store secrets in OpenBao (if using existing bao) ─────────────────────────

if [ "${USE_EXISTING_BAO}" = "true" ] && [ -n "${BAO_ROOT_TOKEN:-}" ]; then
    step "Store Secrets in OpenBao"

    # Small helpers around common.sh's bao_exec / bao_exec_stdin (which pass
    # the root token on stdin). `_bao` runs a bao command in the pod;
    # `_bao_stdin` pipes stdin through (so values like `tt_token=-` read from it).
    _bao() { bao_exec "$@" >/dev/null 2>&1; }
    _bao_stdin() { bao_exec_stdin "$@" >/dev/null 2>&1; }

    # kv-v2 mount may already exist — ignore "already enabled" errors.
    _bao secrets enable -path=secret kv-v2 || true

    # Per-role tokens. Values piped via stdin, like the root token — never
    # in `ps`, never on disk.
    for ROLE in $ROLES; do
        token="${TOKENS[$ROLE]:-}"
        [ -z "$token" ] && continue
        if printf '%s' "$token" | _bao_stdin kv put \
                "secret/channelmaster/${PROFILE}/agents/${ROLE}" tt_token=-; then
            ok "Stored ${ROLE} token"
        else
            fail "Failed to store ${ROLE} token"
            exit 1
        fi
    done

    # SSH deploy key — still on disk for kustomize's file-based Secret, but
    # vault storage goes via stdin.
    if [ -f "${OVERLAY_DIR}/id_ed25519" ]; then
        if base64 < "${OVERLAY_DIR}/id_ed25519" | tr -d '\n' | _bao_stdin kv put \
                "secret/channelmaster/${PROFILE}/ssh/deploy_key" key_b64=-; then
            ok "Stored SSH deploy key"
        else
            fail "Failed to store SSH deploy key"
            exit 1
        fi
    fi

    # K8s auth for channelmaster ServiceAccount
    info "Configuring K8s auth..."
    _bao auth enable kubernetes || true  # already-enabled is fine

    # Configure k8s-auth with the cluster's service-account reviewer JWT.
    # Inline shell because the host comes from the pod's environment. The
    # CA cert and JWT go in as @file, which bao reads itself, so the JWT is
    # not in any argv inside the pod. The bao binary comes in as $0 so the
    # script text holds no variables from this side.
    if bao_pod_sh '
SA_DIR=/var/run/secrets/kubernetes.io/serviceaccount
"$0" write auth/kubernetes/config \
    kubernetes_host="https://${KUBERNETES_SERVICE_HOST}:${KUBERNETES_SERVICE_PORT}" \
    kubernetes_ca_cert=@"$SA_DIR/ca.crt" \
    token_reviewer_jwt=@"$SA_DIR/token"' "$BAO_BIN" </dev/null >/dev/null 2>&1; then
        ok "K8s auth configured"
    else
        fail "Failed to configure K8s auth in vault"
        exit 1
    fi

    # Profile-scoped policy (piped via stdin — no temp file in the pod).
    POLICY="path \"secret/data/channelmaster/${PROFILE}/agents/*\" { capabilities = [\"read\"] }
path \"secret/data/channelmaster/${PROFILE}/ssh/deploy_key\" { capabilities = [\"read\"] }"
    if printf '%s\n' "$POLICY" | _bao_stdin policy write \
            "channelmaster-${PROFILE}-policy" -; then
        ok "Policy channelmaster-${PROFILE}-policy written"
    else
        fail "Failed to write vault policy"
        exit 1
    fi

    # K8s-auth role binding the policy to this deployment's ServiceAccount.
    if _bao write "auth/kubernetes/role/channelmaster-${PROFILE}" \
            bound_service_account_names="${PROFILE}-channelmaster" \
            bound_service_account_namespaces="$NAMESPACE" \
            policies="channelmaster-${PROFILE}-policy" \
            ttl=1h max_ttl=4h; then
        ok "K8s-auth role channelmaster-${PROFILE} configured"
    else
        fail "Failed to configure K8s-auth role"
        exit 1
    fi
fi

# ── Done ─────────────────────────────────────────────────────────────────────

DEPLOY="${PROFILE}-channelmaster"
echo ""
echo ""
echo ""
echo -e "  ${G}┌─── deploy complete ──────────────────────────────────────────────────────────────────────────────┐${D}"
echo -e "  ${G}│${D}"
echo -e "  ${G}│${D}  ${C}logs${D}       ttcm logs -f                 ${DIM}# or: kubectl -n ${NAMESPACE} logs -f deploy/${DEPLOY}${D}"
echo -e "  ${G}│${D}  ${C}attach${D}     ttcm attach <role>           ${DIM}# tmux pane of that role's agent${D}"
echo -e "  ${G}│${D}  ${C}shell${D}      ttcm shell                   ${DIM}# bash inside the pod${D}"
echo -e "  ${G}│${D}  ${C}login${D}      ttcm login <role>            ${DIM}# per-agent Claude Code login${D}"
echo -e "  ${G}│${D}  ${C}restart${D}    ttcm restart                 ${DIM}# rollout restart, PVCs preserved${D}"
echo -e "  ${G}│${D}  ${C}stop${D}       ttcm stop                    ${DIM}# or: kubectl delete -k k8s/overlays/${PROFILE}/${D}"
echo -e "  ${G}│${D}  ${C}redeploy${D}   ttcm k8s ${CONFIG_DIR}"
echo -e "  ${G}│${D}"
echo -e "  ${G}│${D}  ${DIM}ttcm commands auto-detect backend + profile. Use --profile NAME to disambiguate.${D}"
echo -e "  ${G}└──────────────────────────────────────────────────────────────────────────────────────────────────┘${D}"
echo ""
echo ""
echo ""
echo -e "  ${Y}┌─── first-run Claude Code login (per agent) ──────────────────────────────────────────────────────┐${D}"
echo -e "  ${Y}│${D}"
echo -e "  ${Y}│${D}  Each agent has its own Claude Code config dir, so every role needs its own login."
echo -e "  ${Y}│${D}  For each role below, run \`ttcm login <role>\` and complete the OAuth flow:"
echo -e "  ${Y}│${D}"
for ROLE in $ROLES; do
    echo -e "  ${Y}│${D}      ${C}ttcm login ${ROLE}${D}"
done
echo -e "  ${Y}│${D}"
echo -e "  ${Y}│${D}  Then restart the deployment so agents pick up the new credentials:"
echo -e "  ${Y}│${D}      ${C}ttcm restart${D}"
echo -e "  ${Y}│${D}"
echo -e "  ${Y}│${D}  ${DIM}Or, if you use API-key auth instead, set ANTHROPIC_API_KEY on the Deployment and skip${D}"
echo -e "  ${Y}│${D}  ${DIM}the per-agent login dance — one key serves all roles.${D}"
echo -e "  ${Y}└──────────────────────────────────────────────────────────────────────────────────────────────────┘${D}"
echo ""
