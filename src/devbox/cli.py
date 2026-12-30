"""devbox: manage per-project Claude Code & Antigravity CLI dev boxes (wraps terraform, aws, ssh and gh)."""

import argparse
import contextlib
import functools
import getpass
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # needs an editable install (`uv tool install -e .`)
PROJECTS = ROOT / "infra" / "projects"
TF_DIR = ROOT / "infra" / "terraform"
SCRIPTS = ROOT / "infra" / "scripts"
LIVE = "Name=instance-state-name,Values=pending,running,stopping,stopped"
# Shared, project-independent resources a scoped plan may create (the first `devbox add` makes them).
SHARED = ("aws_security_group.eice", "aws_ec2_instance_connect_endpoint.this")
PROFILE = os.environ.get("DEVBOX_AWS_PROFILE", "devbox")
REGION = ""  # set in main(): --region or `region` in terraform.tfvars
REGION_RE = re.compile(r"[a-z0-9-]+")
# GitHub owner: alphanumerics and hyphens; repo name: also _ and ., but not "." or "..".
REPO_RE = re.compile(r"[A-Za-z0-9-]+/(?!\.\.?$)[A-Za-z0-9_.-]+")
# Hostname or *.hostname. The last label starts with a letter, so IPs (e.g. IMDS) don't match.
DOMAIN_RE = re.compile(r"(\*\.)?([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
# `devbox secrets`: these have their own destination; any other name is an env var for the agents.
BUILTIN_SECRETS = ("GITHUB_TOKEN", "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
SECRETS_DIR = "/etc/devbox/secrets.d"  # also in bootstrap.sh and the *-rc.service units
# The suffix keeps out names that change how programs run (PATH, LD_PRELOAD, BASH_ENV, *_BASE_URL).
SECRET_RE = re.compile(r"[A-Z][A-Z0-9_]*_(KEY|TOKEN|SECRET|PASSWORD)")
# Files hold NAME='value', read by both systemd and sh: no single quote, backslash or newline.
SECRET_VALUE_RE = re.compile(r"[ -&(-\[\]-~]+")
GITHUB_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")  # same check as bootstrap.sh
NOT_ON_BOX = {
    "ANTHROPIC_": "would override the claude.ai login Remote Control needs",
    "CLAUDE_": "would override the claude.ai login Remote Control needs",
    "GH_": "use GITHUB_TOKEN to replace the agent's GitHub token",
    "GITHUB_": "use GITHUB_TOKEN to replace the agent's GitHub token",
    "MODAL_": "the agent must not hold Modal credentials",
    "WANDB_": "W&B is a Modal secret: modal secret create wandb WANDB_API_KEY=<key>",
    "AWS_": "the box must not hold AWS credentials",
}


def die(msg: str):
    sys.exit(f"error: {msg}")


def run(*cmd: str, capture=False, input=None, check=True, cwd=None, env=None):
    """Run cmd; stderr always goes to the terminal. Returns stdout (capture) or the exit code."""
    try:
        r = subprocess.run(
            cmd,
            text=not isinstance(input, bytes),
            input=input,
            stdout=subprocess.PIPE if capture else None,
            cwd=cwd,
            env=env,
            check=False,
        )
    except FileNotFoundError:
        die(f"{cmd[0]} not found on PATH (see README prerequisites)")
    if check and r.returncode:
        die(f"`{' '.join(cmd[:3])} ...` failed (exit {r.returncode})")
    return r.stdout.strip() if capture else r.returncode


@functools.cache
def aws_env() -> dict:
    """Child env with the deployer role's temporary credentials, resolved once per invocation.
    The AWS CLI prompts for MFA on the tty (stdin inherited) and caches the session itself;
    devbox only puts the keys into child environments, never on disk."""
    out = run(
        "aws", "configure", "export-credentials", "--profile", PROFILE, "--format", "process", capture=True
    )
    c = json.loads(out)
    env = {k: v for k, v in os.environ.items() if k not in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE")}
    env.update(
        AWS_ACCESS_KEY_ID=c["AccessKeyId"],
        AWS_SECRET_ACCESS_KEY=c["SecretAccessKey"],
        AWS_SESSION_TOKEN=c["SessionToken"],
    )
    return env


def aws(*args: str, **kw):
    return run("aws", "--region", REGION, *args, capture=True, env=aws_env(), **kw)


def tf(*args: str, **kw):
    # The GitHub provider authenticates as you via your `gh` login; the token lives only in
    # this child's environment (never your shell, state, or a box).
    env = aws_env().copy()
    env["GITHUB_TOKEN"] = run("gh", "auth", "token", capture=True)
    return run("terraform", f"-chdir={TF_DIR}", *args, env=env, **kw)


def default_region() -> str | None:
    f = TF_DIR / "terraform.tfvars"
    m = f.exists() and re.search(r'^\s*region\s*=\s*"([^"]+)"', f.read_text(), re.MULTILINE)
    return m.group(1) if m else None


def project_file(name: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        die(f"invalid project name {name!r} (lowercase letters, digits, hyphens)")
    return PROJECTS / f"{name}.json"


def load_project(name: str) -> dict:
    f = project_file(name)
    if not f.exists():
        die(f"{f.relative_to(ROOT)} not found")
    return json.loads(f.read_text())


def instance_ids(name: str) -> list[str]:
    load_project(name)
    out = aws(
        "ec2", "describe-instances",
        "--filters", f"Name=tag:Project,Values={name}", LIVE,
        "--query", "Reservations[].Instances[].InstanceId", "--output", "text",
    )  # fmt: skip
    return [i for i in out.split() if i != "None"]


def instance_id(name: str) -> str:
    ids = instance_ids(name)
    if not ids:
        die(f"no box found for project {name}")
    if len(ids) > 1:
        die(f"multiple instances for Project={name}: {' '.join(ids)}")
    return ids[0]


def state(iid: str) -> str:
    return aws(
        "ec2", "describe-instances", "--instance-ids", iid,
        "--query", "Reservations[0].Instances[0].State.Name", "--output", "text",
    )  # fmt: skip


def plan_violations(plan: dict, name: str, action: str) -> tuple[int, list[str]]:
    """Count this project's `action` changes; list every change outside it (or of another kind)."""
    mine = (f'module.devbox["{name}"]', f'module.github_project["{name}"]')
    n, bad = 0, []
    for rc in plan.get("resource_changes", []):
        addr, acts = rc["address"], rc["change"]["actions"]
        if acts in (["no-op"], ["read"]) or (addr.startswith(SHARED) and acts == ["create"]):
            continue
        if addr.startswith(mine) and acts == [action]:
            n += 1
        else:
            bad.append(f"{addr} {','.join(acts)}")
    return n, bad


def scoped_apply(name: str, action: str):
    """Plan, refuse anything beyond `action` on this project's resources, confirm, apply."""
    plan = "devbox.tfplan"
    try:
        tf("plan", f"-out={plan}")
        n, bad = plan_violations(json.loads(tf("show", "-json", plan, capture=True)), name, action)
        if bad:
            die(f"plan touches more than {name}'s {action}; aborting:\n  " + "\n  ".join(bad))
        if not n:
            die(f"plan has nothing to {action} for {name}")
        if input(f"Plan will {action} {n} resources for {name}. Apply? [y/N] ").lower() != "y":
            die("declined")
        tf("apply", plan)
    finally:
        (TF_DIR / plan).unlink(missing_ok=True)


def git_commit(path: Path, msg: str):
    rel = str(path.relative_to(ROOT))
    run("git", "add", "-A", "--", rel, cwd=ROOT)
    run("git", "commit", "-m", msg, "--", rel, cwd=ROOT)


@contextlib.contextmanager
def ssh_opts(iid: str, os_user: str):
    """Yield ssh/scp options for the EC2 Instance Connect Endpoint with a throwaway key (valid 60s
    on the box). `aws ec2-instance-connect ssh` can't run a remote command, hence plain ssh + open-tunnel."""
    with tempfile.TemporaryDirectory() as d:
        key = f"{d}/key"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key)
        aws(
            "ec2-instance-connect", "send-ssh-public-key", "--instance-id", iid,
            "--instance-os-user", os_user, "--ssh-public-key", f"file://{key}.pub",
        )  # fmt: skip
        # ponytail: host key accepted per connection (tmp known_hosts); the IAM-authenticated
        # tunnel to the instance's private IP is the trust anchor. Pin keys if that ever matters.
        # -F /dev/null isolates from ~/.ssh/config (prevents accidental ForwardAgent / SendEnv).
        yield [
            "-F", "/dev/null",
            "-i", key, "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15",
            "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
            "-o", "ClearAllForwardings=yes", "-o", "AddKeysToAgent=no",
            "-o", f"ProxyCommand=aws --region {REGION} ec2-instance-connect open-tunnel --instance-id %h",
            "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={d}/known_hosts",
        ]  # fmt: skip


def ssh(iid: str, remote_cmd: str | None = None, input=None, os_user: str = "admin") -> int:
    """Interactive (with a tty) when input is None; otherwise input is fed to remote_cmd's stdin."""
    with ssh_opts(iid, os_user) as opts:
        return run(
            "ssh", *opts, *(["-t"] if input is None else []),
            f"{os_user}@{iid}", *([remote_cmd] if remote_cmd else []),
            input=input, check=False, env=aws_env(),
        )  # fmt: skip


def scp_paths(paths: list[str], host: str) -> list[str]:
    """Map `:path` (box side) to `host:path`. Either the destination or every source is on the box."""
    if len(paths) < 2:
        die("need at least SRC and DST")
    remote = [p.startswith(":") for p in paths]
    if remote[-1] == any(remote[:-1]) or (not remote[-1] and not all(remote[:-1])):
        die("prefix the box side with ':' (e.g. :/data/shared/x), on DST or on every SRC, not both")
    return [f"{host}{p}" if r else p for p, r in zip(paths, remote)]


def connect(name: str) -> str:
    """Start the box if needed and wait until admin can SSH in (first boot creates admin)."""
    iid = instance_id(name)
    if state(iid) != "running":
        print(f"Starting {iid}...")
        aws("ec2", "start-instances", "--instance-ids", iid)
        aws("ec2", "wait", "instance-running", "--instance-ids", iid)
    print("Waiting for SSH...")
    for _ in range(18):
        if ssh(iid, "true", input="") == 0:
            return iid
        time.sleep(10)
    die(f"could not SSH to {iid} as admin after ~3 min (first boot still running bootstrap?)")


# --- commands


def cmd_ls(_):
    out = aws(
        "ec2", "describe-instances", "--filters", "Name=tag-key,Values=Project", LIVE,
        "--query", "Reservations[].Instances[].[Tags[?Key==`Project`]|[0].Value,State.Name]",
        "--output", "json",
    )  # fmt: skip
    states = dict(json.loads(out or "[]"))
    print(f"{'NAME':20} {'REPO':35} STATE")
    for f in sorted(PROJECTS.glob("*.json")):
        print(f"{f.stem:20} {json.loads(f.read_text())['repo']:35} {states.get(f.stem, 'none')}")


def cmd_add(a):
    f = project_file(a.name)
    if f.exists():
        die(f"{f.relative_to(ROOT)} already exists")
    if not REPO_RE.fullmatch(a.repo):
        die(f"invalid GitHub repo {a.repo!r} (expected owner/name)")
    if run("gh", "repo", "view", a.repo, "--json", "name", capture=True, check=False) == "":
        die(f"GitHub repo {a.repo} not found")
    data = {"repo": a.repo}
    if a.type:
        data["instance_type"] = a.type
    if a.data_gb:
        data["data_gb"] = a.data_gb
    f.write_text(json.dumps(data, indent=2) + "\n")
    done = False
    try:
        scoped_apply(a.name, "create")
        done = True
    finally:
        if not done:
            f.unlink()
            print(f"removed {f.relative_to(ROOT)}", file=sys.stderr)
    git_commit(f, f"Add project {a.name}")
    print(f"Next: devbox secrets {a.name}, then devbox open {a.name}")


def cmd_init_project(a):
    """New dir: render the template, commit, create the private GitHub repo and push.
    Existing git repo: render the template into it and leave the diff for you to review."""
    project_file(a.name)  # same name rules as the template and `devbox add`
    src = run("gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner", capture=True, cwd=ROOT)
    owner, devbox_repo = src.split("/")
    dest = Path(a.path or a.name).resolve()
    existing = (dest / ".git").exists()
    if (dest / ".copier-answers.yml").exists():
        die(f"{dest} already uses the template; update it with `uvx copier update` there")
    if dest.exists() and not existing and any(dest.iterdir()):
        die(f"{dest} is not empty and not a git repo")
    if (
        not existing
        and subprocess.run(["gh", "repo", "view", f"{owner}/{a.name}"], capture_output=True).returncode == 0
    ):
        die(f"{owner}/{a.name} already exists on GitHub; clone it and rerun with --path <clone>")
    run(
        "uvx", "copier", "copy", f"gh:{src}", str(dest), "-d", f"project_name={a.name}",
        "-d", f"github_owner={owner}", "-d", f"devbox_repo={devbox_repo}",
    )  # fmt: skip
    if existing:
        repo = run("gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner",
                   capture=True, check=False, cwd=dest) or f"{owner}/<repo>"  # fmt: skip
        print(f"Template applied to {dest}. Review `git diff`, then commit and push.")
    else:
        repo = f"{owner}/{a.name}"
        run("git", "init", "-q", cwd=dest)
        run("git", "add", "-A", cwd=dest)
        run("git", "commit", "-qm", "Init from devbox template", cwd=dest)
        vis = "--public" if a.public else "--private"
        run("gh", "repo", "create", repo, vis, "--source", ".", "--push", cwd=dest)
    print(f"Next: devbox add {a.name} {repo}")


def cmd_auth(_):
    aws_env()  # MFA prompt if the cached session expired
    print(aws("sts", "get-caller-identity", "--output", "table"))


def cmd_tf(a):
    """Terraform in infra/terraform with the deployer credentials and your gh login (Terraform can't prompt for MFA)."""
    sys.exit(tf(*a.args, check=False))


def cmd_open(a):
    iid = connect(a.name)
    if a.admin:
        print("Admin shell (sudo available). Never run repo code here.")
        sys.exit(ssh(iid, os_user="admin"))
    print(
        "First time? `claude auth login` (claude.ai login, NOT setup-token) and/or "
        "`cd /data/repo && agy` to sign in (then restart agy-rc from `devbox open --admin`)."
    )
    sys.exit(ssh(iid, os_user="ubuntu"))


def cmd_cp(a):
    """scp -r as ubuntu, so copied files belong to the agent user."""
    scp_paths(a.paths, "")  # catch bad arguments before starting the box
    if missing := [p for p in a.paths[:-1] if not p.startswith(":") and not Path(p).exists()]:
        die(f"no such file or folder: {', '.join(missing)}")
    iid = connect(a.name)
    paths = scp_paths(a.paths, f"ubuntu@{iid}")
    with ssh_opts(iid, "ubuntu") as opts:
        sys.exit(run("scp", "-r", *opts, "--", *paths, check=False, env=aws_env()))


def cmd_start(a):
    iid = instance_id(a.name)
    print(f"Starting {iid}")
    aws("ec2", "start-instances", "--instance-ids", iid)


def cmd_stop(a):
    iid = instance_id(a.name)
    print(f"Stopping {iid}")
    aws("ec2", "stop-instances", "--instance-ids", iid)


def cmd_status(a):
    iid = instance_id(a.name)
    print(iid, state(iid))


def secret_name_error(name: str) -> str | None:
    """Why `name` can't be a custom box secret, or None if it can."""
    for prefix, why in NOT_ON_BOX.items():
        if name.startswith(prefix):
            return f"{name}: {why}"
    if not SECRET_RE.fullmatch(name):
        return "secret names must look like OPENROUTER_API_KEY (ending in _KEY, _TOKEN, _SECRET or _PASSWORD)"
    return None


def set_github_token(iid: str, tok: str):
    """Store the token and re-run setup, which also restarts the agents."""
    cmd = (
        "sudo install -D -o root -g root -m 0600 /dev/stdin /etc/devbox/github_token"
        " && sudo systemctl restart setup-boot.service"
    )
    if ssh(iid, cmd, input=tok):
        die("failed to store the token on the box")
    print("  stored on the box and re-ran setup (git credentials, clone)")


def apply_secrets(iid: str, name: str, restart: bool = True):
    """Agents read their secrets only at start. Boxes set up before SECRETS_DIR existed need a sync first."""
    if ssh(iid, f"grep -qF {SECRETS_DIR} /etc/systemd/system/claude-rc.service", input=""):
        die(f"secrets updated, but the box's scripts are too old to load them; run: devbox sync {name}")
    if restart and ssh(iid, "sudo systemctl restart claude-rc agy-rc", input=""):
        die("secrets updated, but restarting the agents failed")
    print("Restarted the agents. In shells that are already open, log in again to pick up the change.")


def cmd_secrets(a):
    """Values go only through subprocess stdin: never argv, local disk, shell history or Terraform.

    Custom secrets are one root-owned file each in SECRETS_DIR. Root writes only there, never to a path
    the agent controls; the agent can read its secrets but not change what the next start loads."""
    repo = load_project(a.name)["repo"]
    if a.list:
        if a.keys or a.rm:
            die("--list takes no secret names and can't be combined with --rm")
        if ssh(
            connect(a.name),
            f"ls {SECRETS_DIR} 2>/dev/null | sed '/^GH_TOKEN[.]env$/d; s/[.]env$//'",
            input="",
        ):
            die("could not list the box's secrets")
        return
    if a.rm and not a.keys:
        die("--rm needs at least one secret name")
    keys = list(dict.fromkeys(a.keys or BUILTIN_SECRETS))
    custom = [k for k in keys if k not in BUILTIN_SECRETS]
    if a.rm and len(custom) != len(keys):
        die(f"--rm works only on custom secrets; revoke {', '.join(BUILTIN_SECRETS)} at the provider")
    for k in custom:
        if err := secret_name_error(k):
            die(err)

    if a.rm:
        iid = connect(a.name)
        files = " ".join(f"{SECRETS_DIR}/{k}.env" for k in custom)
        # ls names any missing file on stderr; then nothing is removed and the agents keep running.
        if ssh(iid, f"ls -- {files} >/dev/null && sudo rm -f -- {files}", input=""):
            die(f"nothing removed; see `devbox secrets {a.name} --list`")
        apply_secrets(iid, a.name)
        return

    # Prompt for (and check) everything before the slow part, starting the box.
    print("Empty input skips a secret. Input is hidden.")
    where = {"GITHUB_TOKEN": "agent machine-user token -> box, root-only"}
    where |= dict.fromkeys(BUILTIN_SECRETS[1:], f"-> {repo} env modal")
    vals = {}
    for k in keys:
        if val := getpass.getpass(f"{k} ({where.get(k, '-> box, READABLE BY THE AGENT')}): ").strip():
            if k == "GITHUB_TOKEN" and not GITHUB_TOKEN_RE.fullmatch(val):
                die("GITHUB_TOKEN: a GitHub token has only letters, digits and underscores")
            if k in custom and not SECRET_VALUE_RE.fullmatch(val):
                die(f"{k}: value must be printable ASCII without single quotes or backslashes")
            vals[k] = val

    for k in BUILTIN_SECRETS[1:]:
        if k in vals:
            run("gh", "secret", "set", k, "--env", "modal", "--repo", repo, input=vals[k])
    to_box = [k for k in custom if k in vals]
    new_token = vals.get("GITHUB_TOKEN")
    if to_box or new_token:
        iid = connect(a.name)
    for k in to_box:
        cmd = f"sudo install -D -o root -g ubuntu -m 0640 /dev/stdin {SECRETS_DIR}/{k}.env"
        if ssh(iid, cmd, input=f"{k}='{vals[k]}'\n"):
            die(f"failed to store {k} on the box")
        print(f"  stored {k} on the box")
    if new_token:
        set_github_token(iid, new_token)
    if to_box:
        apply_secrets(iid, a.name, restart=not new_token)
        print("Sandboxed commands reach only allowlisted domains (`devbox network`). For a new API:")
        print(f"  devbox network allow <domain> --sync {a.name}")
    if not a.keys:
        print("W&B (if used) is a Modal secret, never a GitHub one. With the Modal CLI on the")
        print("dedicated workspace, run once:  modal secret create wandb WANDB_API_KEY=<key>")


def set_domains(domains: list[str], scripts_dir: Path = SCRIPTS):
    """Write the allowlist into both agents' policies. Claude's list is the source; agy's `read_url` rules
    are derived from it (they always cover subdomains, so `x.com` and `*.x.com` become one rule)."""
    claude, agy = scripts_dir / "managed-settings.json", scripts_dir / "agy-settings.json"
    allow = [r for r in json.loads(agy.read_text())["permissions"]["allow"] if not r.startswith("read_url(")]
    allow += dict.fromkeys(f"read_url({d.removeprefix('*.')})" for d in domains)
    new = {}
    # Replace only the array's text, so the rest of the hand-formatted file stays as it is.
    for f, key, items, indent in ((claude, "allowedDomains", domains, 8), (agy, "allow", allow, 6)):
        body = ",\n".join(" " * indent + json.dumps(i) for i in items)
        head, *tail = f.read_text().split(f'"{key}": [')
        if len(tail) != 1:
            die(f"expected one {key} list in {f.name}, found {len(tail)}")
        _, end = json.JSONDecoder().raw_decode("[" + tail[0])  # finds the real end, even with ] in a string
        new[f] = f'{head}"{key}": [\n{body}\n{" " * (indent - 2)}]{tail[0][end - 1 :]}'
        json.loads(new[f])
    for f, text in new.items():
        f.write_text(text)


def cmd_network(a):
    """Show or edit the domains sandboxed agent commands can reach (shared by all projects)."""
    policy = json.loads((SCRIPTS / "managed-settings.json").read_text())
    current = policy["sandbox"]["network"]["allowedDomains"]
    if a.action == "list":
        if a.domains or a.sync:
            die("`network list` takes no domains or --sync")
        print("\n".join(current))
        return
    if not a.domains:
        die(f"`network {a.action}` needs at least one domain")
    if a.sync:
        load_project(a.sync)  # catch a typo before changing the files
    domains = list(dict.fromkeys(d.lower() for d in a.domains))
    if bad := [d for d in domains if not DOMAIN_RE.fullmatch(d)]:
        die(f"not a domain: {', '.join(bad)} (use example.com or *.example.com; no scheme, path, port or IP)")
    if a.action == "allow":
        new = current + [d for d in domains if d not in current]
    else:
        if missing := [d for d in domains if d not in current]:
            die(f"not on the allowlist: {', '.join(missing)}")
        new = [d for d in current if d not in domains]
        if not new:
            die("refusing to empty the allowlist")
    if new == current:
        print("Already allowed; files unchanged.")
    else:
        set_domains(new)
        print("Updated managed-settings.json and agy-settings.json in infra/scripts. Commit them to keep it.")
    if a.sync:
        cmd_sync(argparse.Namespace(name=a.sync))
    else:
        print("Boxes pick this up on their next: devbox sync <name>")


def script_files(scripts_dir: Path = SCRIPTS) -> list[Path]:
    return [f for f in sorted(scripts_dir.iterdir()) if f.is_file() and not f.name.startswith(".")]


def cmd_sync(a):
    """Push infra/scripts/* to /opt/devbox/scripts (root-owned) and re-run bootstrap."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for f in script_files():
            ti = t.gettarinfo(f, f.name)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mode = 0o755 if f.suffix == ".sh" else 0o644
            with f.open("rb") as fh:
                t.addfile(ti, fh)
    iid = connect(a.name)
    cmd = "sudo tar -x -C /opt/devbox/scripts && sudo systemctl restart setup-boot.service"
    if ssh(iid, cmd, input=buf.getvalue()):
        die("sync failed")
    print(f"Synced {SCRIPTS.relative_to(ROOT)} to {iid} and re-ran bootstrap")


def cmd_retire(a):
    f = project_file(a.name)
    load_project(a.name)
    content = f.read_text()
    print(
        f"This DESTROYS the box, data volume, GitHub modal environment, branch protection and agent\n"
        f"collaborator access for {a.name!r}. The GitHub repo is untouched; a final data-volume snapshot is kept."
    )
    if input("Type the project name to confirm: ") != a.name:
        die("confirmation mismatch")

    ids = instance_ids(a.name)  # stop first so the data volume detaches cleanly
    if len(ids) > 1:
        die(f"multiple instances for Project={a.name}: {' '.join(ids)}")
    if ids:
        print(f"Stopping {ids[0]}...")
        aws("ec2", "stop-instances", "--instance-ids", ids[0])
        aws("ec2", "wait", "instance-stopped", "--instance-ids", ids[0])

    outputs = tf("output", "-json", "projects", capture=True, check=False) or "{}"
    volid = json.loads(outputs).get(a.name, {}).get("data_volume_id")
    f.unlink()
    done = False
    try:
        scoped_apply(a.name, "delete")
        done = True
    finally:
        if not done:
            f.write_text(content)
            print(f"restored {f.relative_to(ROOT)}", file=sys.stderr)

    # final_snapshot=true leaves a snapshot; it can take a moment to appear.
    snaps = ""
    for _ in range(10 if volid else 0):
        snaps = aws(
            "ec2", "describe-snapshots", "--owner-ids", "self",
            "--filters", f"Name=volume-id,Values={volid}",
            "--query", "Snapshots[].SnapshotId", "--output", "text",
        )  # fmt: skip
        if snaps:
            break
        time.sleep(10)
    if snaps:
        print(f"Final snapshot(s) of {volid}: {snaps}")
        print(
            f"Delete later: aws ec2 delete-snapshot --profile {PROFILE} --snapshot-id <id> --region {REGION}"
        )
    else:
        print(f"warning: no final snapshot found yet for volume {volid or '(unknown)'}", file=sys.stderr)

    git_commit(f, f"Retire project {a.name}")
    print(f"Reminder: revoke the agent machine-user token you stored for {a.name}.")


def main():
    global REGION
    p = argparse.ArgumentParser(prog="devbox", description=__doc__)
    p.add_argument("--region", default=default_region(), help="default: region in terraform.tfvars")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def cmd(name, fn, help, with_name=True):
        sp = sub.add_parser(name, help=help, description=help)
        if with_name:
            sp.add_argument("name", help="project name")
        sp.set_defaults(fn=fn)
        return sp

    cmd(
        "auth", cmd_auth, f"get deployer credentials (profile {PROFILE}, MFA); show identity", with_name=False
    )
    tfp = cmd(
        "tf",
        cmd_tf,
        "run terraform in infra/terraform as the deployer, e.g. `devbox tf plan`",
        with_name=False,
    )
    tfp.add_argument("args", nargs=argparse.REMAINDER, help="terraform arguments")
    cmd("ls", cmd_ls, "list projects with repo and box state", with_name=False)
    init = cmd(
        "init-project",
        cmd_init_project,
        "create a project repo from the template (or apply it to an existing repo)",
    )
    init.add_argument(
        "--path", help="target dir (default: ./NAME); an existing git repo gets the template applied"
    )
    init.add_argument(
        "--public", action="store_true", help="create the GitHub repo public (default: private)"
    )
    add = cmd("add", cmd_add, "add a project: write its JSON, apply (scoped), commit")
    add.add_argument("repo", help="GitHub repo, owner/name (must exist)")
    add.add_argument("--type", help="instance type (default from tfvars)")
    add.add_argument("--data-gb", type=int, help="data volume size (default from tfvars)")
    open_cmd = cmd(
        "open", cmd_open, "start the box if needed and open a shell as ubuntu (use --admin for sudo)"
    )
    open_cmd.add_argument("--admin", action="store_true", help="connect as admin (sudo available)")
    cp = cmd(
        "cp", cmd_cp, "copy files/folders to or from the box as ubuntu (scp -r); ':path' is the box side"
    )
    cp.add_argument(
        "paths",
        nargs="+",
        metavar="PATH",
        help="SRC... DST, e.g. ./data :/data/shared/  or  :/data/shared/out .",
    )
    cmd("start", cmd_start, "start the box")
    cmd("stop", cmd_stop, "stop the box")
    cmd("status", cmd_status, "show the box state")
    sec = cmd(
        "secrets", cmd_secrets, "set or replace secrets, hidden input (default: GitHub and Modal tokens)"
    )
    sec.add_argument(
        "keys",
        nargs="*",
        metavar="KEY",
        help=f"only these: {', '.join(BUILTIN_SECRETS)}, or any env var for the agents, e.g. OPENROUTER_API_KEY",
    )
    sec.add_argument("--list", action="store_true", help="list the names of custom secrets on the box")
    sec.add_argument("--rm", action="store_true", help="remove the given custom secrets from the box")
    net = cmd(
        "network",
        cmd_network,
        "list, allow or remove domains the agents can reach (all projects)",
        with_name=False,
    )
    net.add_argument("action", nargs="?", choices=("list", "allow", "remove"), default="list")
    net.add_argument(
        "domains", nargs="*", metavar="DOMAIN", help="openrouter.ai, or '*.example.com' for subdomains"
    )
    net.add_argument("--sync", metavar="NAME", help="then push it to this project's box (runs `devbox sync`)")
    cmd("sync", cmd_sync, "push infra/scripts to the box and re-run its bootstrap")
    cmd("retire", cmd_retire, "destroy a project's resources (scoped), keep final snapshot and repo")

    a = p.parse_args()
    if not a.region:
        die("no region: set `region` in infra/terraform/terraform.tfvars or pass --region")
    if not REGION_RE.fullmatch(a.region):
        die(f"invalid AWS region {a.region!r}")
    REGION = a.region
    try:
        a.fn(a)
    except KeyboardInterrupt:
        sys.exit(130)
