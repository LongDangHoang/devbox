#!/usr/bin/env bash
# Idempotent boot setup; runs as root from setup-boot.service on every boot.
# The agent (ubuntu) is untrusted: root never writes into ubuntu-owned paths (/data, $H);
# those writes go through as_u. No ubuntu-controlled code runs here outside a sandbox. Agents run
# from root-owned system units (claude-rc, agy-rc) with root-owned binaries and policy, so nothing
# an agent writes changes how the next run is set up.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
export HOME=/root   # systemd system units without User= leave HOME unset; tool installers require it
U=ubuntu
H=/home/$U
SRC=$(dirname "$(readlink -f "$0")")
as_u() { runuser -u "$U" -- env HOME="$H" "$@"; }
umask 022

install -d -m 0755 /etc/devbox

# --- 1. lock down ubuntu: no sudo/lxd/adm. The human logs in (EC2 Instance Connect) as `admin`,
# which has passwordless sudo. The box has no AWS identity, so IMDS holds no credentials.
rm -f /etc/sudoers.d/90-cloud-init-users
for g in sudo lxd adm; do gpasswd -d "$U" "$g" >/dev/null 2>&1 || true; done
# -N: Ubuntu already has a system group `admin`, so a same-name user group would fail (exit 9).
id admin >/dev/null 2>&1 || useradd -m -N -s /bin/bash -G sudo admin   # no password (key-only login)
t=$(mktemp)
echo 'admin ALL=(ALL) NOPASSWD:ALL' > "$t"
visudo -cqf "$t" && install -o root -g root -m 0440 "$t" /etc/sudoers.d/devbox-admin
rm -f "$t"

# --- 2. settings from instance tags (set by Terraform; nothing secret)
IMDS=http://169.254.169.254/latest
T=$(curl -fsS -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 300' "$IMDS/api/token")
tag() { curl -fsS -H "X-aws-ec2-metadata-token: $T" "$IMDS/meta-data/tags/instance/$1"; }
NAME=$(tag Project)
REPO=$(tag Repo)
IDLE=$(tag IdleMinutes)
vol=$(tag DataVolumeId)

# --- 3. data volume -> /data: exactly our EBS volume, found by its NVMe serial
dev=/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${vol//-/}
for _ in $(seq 24); do [[ -b $dev ]] && break; sleep 5; done   # wait up to ~2 min for the attach
[[ -b $dev ]] || { echo "data volume $vol not attached" >&2; exit 1; }
blkid "$dev" >/dev/null || mkfs.ext4 -L devbox-data "$dev"   # format only if no filesystem
mkdir -p /data
mountpoint -q /data || mount "$dev" /data
chown "$U:$U" /data   # fs root of our volume; everything below is created by ubuntu
as_u mkdir -p /data/cache /data/claude /data/gemini /data/shared /data/worktrees

# --- 4. packages (bwrap+socat: Claude Code & agy sandboxes; Node for project tooling; gh root-owned)
apt-get update -qq
apt-get install -y -qq git curl ca-certificates build-essential python3 nodejs bubblewrap socat ec2-instance-connect gh

# Ubuntu 24.04 blocks unprivileged userns by default; allow it for bwrap (Claude) and agy.
if [[ $(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0) == 1 ]]; then
  reload_aa=0
  if [[ ! -f /etc/apparmor.d/bwrap ]]; then
    cat > /etc/apparmor.d/bwrap <<'EOP'
abi <abi/4.0>,
include <tunables/global>
profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
EOP
    reload_aa=1
  fi
  if [[ ! -f /etc/apparmor.d/agy ]]; then
    cat > /etc/apparmor.d/agy <<'EOP'
abi <abi/4.0>,
include <tunables/global>
profile agy /usr/local/bin/agy flags=(unconfined) {
  userns,
  include if exists <local/agy>
}
EOP
    reload_aa=1
  fi
  ((reload_aa)) && { systemctl reload apparmor || true; }
fi

# Org-level Claude Code policy (sandbox, network allowlist, credential deny-reads). Root-owned.
install -D -o root -g root -m 0644 "$SRC/managed-settings.json" /etc/claude-code/managed-settings.json
# Antigravity CLI policy: agy-rc.service bind-mounts these read-only over agy's own config files
# (agy has no root-enforced settings layer). Empty hooks/MCP/plugins = all disabled.
install -d -o root -g root -m 0755 /etc/devbox/empty /etc/devbox/agy
install -o root -g root -m 0644 "$SRC/agy-settings.json" /etc/devbox/agy/settings.json
echo '{}' > /etc/devbox/agy/hooks.json
echo '{}' > /etc/devbox/agy/mcp_config.json
# Instructions both agents load in every session: how gh, git, uv and the network work on this box.
t=$(mktemp)
{
  cat "$SRC/agent-guide.md"
  printf '\nAllowed domains:\n\n'
  # shellcheck disable=SC2016 # the backticks are Markdown
  python3 -I -c 'import json, sys
for d in json.load(open(sys.argv[1]))["sandbox"]["network"]["allowedDomains"]: print(f"- `{d}`")' "$SRC/managed-settings.json"
} > "$t"
install -o root -g root -m 0644 "$t" /etc/claude-code/CLAUDE.md
install -o root -g root -m 0644 "$t" /etc/devbox/agy/AGENTS.md
rm -f "$t"

# System-wide git defaults so branching, worktrees, and `git push` never need to write .git/config.
git config --system branch.autoSetupMerge false
git config --system push.default current
# git gets the token from gh, which reads GH_TOKEN (section 7).
git config --system credential.https://github.com.helper '!/usr/bin/gh auth git-credential'

# --- 5. config files (no secrets): env for idle-stop (root-only), rc.env for agent daemons
t=$(mktemp)
cat > "$t" <<EOV
DEVBOX_PROJECT=$NAME
IDLE_MINUTES=$IDLE
EOV
install -o root -g root -m 0600 "$t" /etc/devbox/env
rm -f "$t"
cat > /etc/devbox/rc.env <<EOV
DEVBOX_PROJECT=$NAME
DEVBOX_SHARED=/data/shared
PATH=$H/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
XDG_CACHE_HOME=/data/cache
UV_CACHE_DIR=/data/cache/uv
UV_PYTHON_INSTALL_DIR=/data/cache/uv-python
EOV
cat > /etc/profile.d/devbox.sh <<'EOV'
export DEVBOX_SHARED=/data/shared
export XDG_CACHE_HOME=/data/cache
export UV_CACHE_DIR=/data/cache/uv
export UV_PYTHON_INSTALL_DIR=/data/cache/uv-python
export PATH="$HOME/.local/bin:$PATH"
# Custom secrets from `devbox secrets` (root:ubuntu 0640, so unreadable and skipped for admin).
for f in /etc/devbox/secrets.d/*.env; do
  if [ -r "$f" ]; then set -a; . "$f"; set +a; fi
done
unset f
EOV

# --- 6. ~/.claude, ~/.claude.json, and ~/.gemini live on /data (all as ubuntu)
as_u bash -euc '
  if [[ -d ~/.claude && ! -L ~/.claude ]]; then cp -an ~/.claude/. /data/claude/ && rm -rf ~/.claude; fi
  [[ -e /data/claude.json || ! -f ~/.claude.json || -L ~/.claude.json ]] || mv ~/.claude.json /data/claude.json
  [[ -e /data/claude.json ]] || echo "{}" > /data/claude.json
  ln -sfn /data/claude ~/.claude
  ln -sfn /data/claude.json ~/.claude.json
  if [[ -d ~/.gemini && ! -L ~/.gemini ]]; then cp -an ~/.gemini/. /data/gemini/ && rm -rf ~/.gemini; fi
  ln -sfn /data/gemini ~/.gemini
  # Mount targets for agy-rc.service policy files (contents are hidden from the daemon).
  mkdir -p /data/gemini/antigravity-cli /data/gemini/config/plugins
  for f in antigravity-cli/settings.json config/hooks.json config/mcp_config.json; do
    [[ -e /data/gemini/$f ]] || echo "{}" > "/data/gemini/$f"
  done
  [[ -e /data/gemini/config/AGENTS.md ]] || : > /data/gemini/config/AGENTS.md
  # Instance name shown in Remote Control (what `agy remote-control start --name` sets).
  python3 -I - "$1" <<"EOP"
import json, os, sys
p = os.path.expanduser("~/.gemini/config/config.json")
try:
    with open(p) as f: c = json.load(f)
except (FileNotFoundError, ValueError): c = {}
if not isinstance(c, dict): c = {}
u = c.get("userSettings")
if not isinstance(u, dict): u = c["userSettings"] = {}
stray = c.pop("cliRemoteControlHostname", None)  # earlier bootstrap wrote it at the top level
if u.get("cliRemoteControlHostname") != sys.argv[1] or stray is not None:
    u["cliRemoteControlHostname"] = sys.argv[1]
    os.makedirs(os.path.dirname(p), exist_ok=True)
    t = p + ".tmp"
    with open(os.open(t, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f: json.dump(c, f, indent=2)
    os.replace(t, p)
EOP
  # Claude sandbox denyWrite targets must exist, or the agent could create them.
  mkdir -p ~/.config/systemd ~/.config/git ~/.local/bin
' _ "$NAME"

# --- 7. GitHub auth: the agent's own scoped token, readable by ubuntu (gh and git push need it).
# Source: /etc/devbox/github_token (root 0600, pushed by `devbox secrets`). Token goes via stdin, not argv.
# GH_TOKEN reaches both agents and login shells like the custom secrets; git asks gh for it (section 4).
# Files under ~/.config or /data wouldn't do: agy's sandbox hides them.
TOKEN_FILE=/etc/devbox/github_token
GH_ENV=/etc/devbox/secrets.d/GH_TOKEN.env
TOKEN=$(cat "$TOKEN_FILE" 2>/dev/null || true)
if [[ $TOKEN =~ ^[A-Za-z0-9_]+$ ]]; then
  install -d -o root -g root -m 0755 /etc/devbox/secrets.d
  printf "GH_TOKEN='%s'\n" "$TOKEN" | install -o root -g "$U" -m 0640 /dev/stdin "$GH_ENV"
  # Fallback login for processes without GH_TOKEN (no keyring: plain hosts.yml).
  # Needs the read:org scope; non-fatal so a GitHub hiccup doesn't block Remote Control.
  as_u gh auth login --hostname github.com --with-token <<< "$TOKEN" || echo "gh login failed (token lacks read:org?)" >&2
else
  rm -f "$GH_ENV"   # never keep serving an older token
  echo "no valid token in $TOKEN_FILE (run: devbox secrets $NAME GITHUB_TOKEN); skipping GitHub auth and clone" >&2
fi
unset TOKEN
# Earlier versions kept a second copy for git's `store` helper, which warns inside read-only sandboxes.
as_u env GIT_CONFIG_NOSYSTEM=1 git config --global --unset-all credential.helper '^store --file /data/git-credentials$' || true
as_u rm -f /data/git-credentials

# --- 8. tools. Claude Code and Antigravity CLI are installed by root and copied root-owned to /usr/local/bin,
# so nothing running as ubuntu can swap the binaries the daemons execute. Updated each boot.
# uv: reinstalled each boot so security fixes land. Fresh installer rather than `uv self update`,
# which would run the ubuntu-owned binary outside the sandbox.
as_u bash -o pipefail -c 'curl -LsSf https://astral.sh/uv/install.sh | sh' || echo "uv install failed; keeping current version" >&2
if [[ -x /root/.local/bin/claude ]]; then
  /root/.local/bin/claude update || echo "claude update failed; keeping current version" >&2
else
  bash -o pipefail -c 'curl -fsSL https://claude.ai/install.sh | bash'
fi
install -o root -g root -m 0755 "$(readlink -f /root/.local/bin/claude)" /usr/local/bin/claude
as_u rm -f "$H/.local/bin/claude" # older ubuntu-owned install would shadow it on PATH

# agy is optional: a failed install leaves agy-rc down but must not block Claude's setup.
if [[ -x /root/.local/bin/agy ]]; then
  /root/.local/bin/agy update || echo "agy update failed; keeping current version" >&2
else
  bash -o pipefail -c 'curl -fsSL https://antigravity.google/cli/install.sh | bash' || echo "agy install failed" >&2
fi
if [[ -x /root/.local/bin/agy ]]; then
  install -o root -g root -m 0755 "$(readlink -f /root/.local/bin/agy)" /usr/local/bin/agy
  /usr/local/bin/agy --version >/dev/null || echo "installed agy does not run standalone" >&2
fi
as_u rm -f "$H/.local/bin/agy" # older ubuntu-owned install would shadow it on PATH

# --- 9. repo (no dependency install here: that would run agent-controlled code unsandboxed)
if [[ ! -d /data/repo/.git && -s $GH_ENV ]]; then
  as_u env GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null bash -euc '
    set -a; . "$1"; set +a
    git -c credential.helper="!/usr/bin/gh auth git-credential" -c core.hooksPath=/dev/null \
      clone "https://github.com/$2.git" /data/repo
  ' _ "$GH_ENV" "$REPO" || echo "clone failed (token set / invite accepted?)" >&2
fi
# Mount targets for agy-rc / claude-rc (workspace hooks/MCP/plugins and git hooks off).
# agy-rc refuses to start if one is a symlink or a file, so drop symlinks; a stray file only blocks agy.
if [[ -d /data/repo ]]; then
  as_u bash -c 'cd /data/repo && for d in .agents .agent _agents _agent; do
    [[ ! -L $d ]] || rm -f "$d"
    mkdir -p "$d" || echo "agy-rc will not start: /data/repo/$d is not a folder" >&2
  done'
fi
[[ -d /data/repo/.git ]] && as_u mkdir -p /data/repo/.git/hooks
# Prune session worktrees untouched for 7 days (sandboxed sessions can't delete siblings).
# Branches stay; only uncommitted work in stale worktrees is lost (keepers belong in /data/shared).
# mtime only and skip symlinks: never run git inside a worktree or follow agent-controlled links.
# ponytail: fixed 7 days, make it a project setting if a project needs longer.
if [[ -d /data/repo/.git ]]; then
  as_u bash -c '
    for wt in /data/repo/.claude/worktrees/* /data/worktrees/*; do
      [[ ! -L $wt && -d $wt && -z $(find "$wt" -mtime -7 -print -quit) ]] && rm -rf --one-file-system "$wt"
    done
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
      git -C /data/repo -c core.fsmonitor=false -c core.hooksPath=/dev/null worktree prune' \
    || echo "worktree prune failed" >&2
fi

# --- 10. services
for f in setup-boot.service claude-rc.service agy-rc.service idle-stop.service idle-stop.timer; do
  install -m 0644 "$SRC/$f" "/etc/systemd/system/$f"
done
systemctl daemon-reload
systemctl enable idle-stop.timer claude-rc.service agy-rc.service
# --no-block: the rc units are ordered after this (still running) unit; a blocking restart would deadlock.
systemctl restart --no-block claude-rc.service agy-rc.service
systemctl start idle-stop.timer

# No lingering user manager: it would start anything in ~/.config/systemd/user at boot, outside any
# sandbox. Undo the earlier agy setup (`agy remote-control start` registers a user service).
loginctl disable-linger "$U" || true
as_u rm -f "$H/.config/systemd/user/default.target.wants/antigravity-cli-daemon.service"
rm -rf /etc/systemd/user/antigravity-cli-daemon.service.d
