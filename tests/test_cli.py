from devbox.cli import plan_violations


def rc(addr, *actions):
    return {"address": addr, "change": {"actions": list(actions)}}


def test_scoped_plan_check():
    plan = {
        "resource_changes": [
            rc('module.devbox["a"].aws_instance.this', "delete"),
            rc('module.github_project["a"].github_branch_protection.default', "delete"),
            rc('module.devbox["a"].data.aws_ami.ubuntu', "read"),
            rc("aws_ec2_instance_connect_endpoint.this", "create"),
            rc("aws_security_group.eice", "create"),
            rc('module.devbox["b"].aws_instance.this', "no-op"),
        ]
    }
    assert plan_violations(plan, "a", "delete") == (2, [])
    # Prefix lookalike, other projects, replace/other actions, and non-create shared changes are violations.
    plan["resource_changes"] += [
        rc("aws_ec2_instance_connect_endpoint.this", "delete"),
        rc('module.devbox["ab"].aws_instance.this', "delete"),
        rc('module.devbox["b"].aws_instance.this', "update"),
        rc('module.devbox["a"].aws_ebs_volume.data', "delete", "create"),
    ]
    n, bad = plan_violations(plan, "a", "delete")
    assert n == 2 and len(bad) == 4


def test_scp_paths():
    import pytest

    from devbox.cli import scp_paths

    h = "ubuntu@i-1"
    assert scp_paths(["a", "b", ":/d"], h) == ["a", "b", "ubuntu@i-1:/d"]
    assert scp_paths([":/x", ":/y", "."], h) == ["ubuntu@i-1:/x", "ubuntu@i-1:/y", "."]
    for bad in (["a", "b"], [":/x", ":/y"], [":/x", "a", "."], ["a"]):
        with pytest.raises(SystemExit):
            scp_paths(bad, h)


def test_cp_checks_paths_before_starting_box(monkeypatch, tmp_path):
    from argparse import Namespace

    import pytest

    from devbox import cli

    def connect(name):
        raise AssertionError("box started")

    monkeypatch.setattr(cli, "connect", connect)
    for paths in ([str(tmp_path / "nope"), ":/d"], [str(tmp_path), "no-colon"]):
        with pytest.raises(SystemExit):
            cli.cmd_cp(Namespace(name="p", paths=paths))
    with pytest.raises(AssertionError, match="box started"):  # an existing folder is accepted
        cli.cmd_cp(Namespace(name="p", paths=[str(tmp_path), ":/d"]))


def test_script_files_skips_hidden_and_dirs(tmp_path):
    from devbox.cli import script_files

    (tmp_path / "bootstrap.sh").write_text("#!/bin/sh\n")
    (tmp_path / ".DS_Store").write_text("junk")
    (tmp_path / "subdir").mkdir()
    assert [p.name for p in script_files(tmp_path)] == ["bootstrap.sh"]


def test_region_and_repo_validation():
    from devbox.cli import REGION_RE, REPO_RE

    assert REGION_RE.fullmatch("ap-southeast-2")
    assert not REGION_RE.fullmatch("us-east-1; id")
    assert REPO_RE.fullmatch("owner/my-repo.1")
    assert not REPO_RE.fullmatch("owner/repo;rm -rf /")
    assert not REPO_RE.fullmatch("just-a-name")
    assert REPO_RE.fullmatch("owner/.github")
    for bad in ("../..", "./x", "owner/..", "owner/.", "own.er/x"):
        assert not REPO_RE.fullmatch(bad)


def test_ssh_opts_isolates_local_config(monkeypatch):
    from devbox import cli

    monkeypatch.setattr(cli, "REGION", "us-west-2")
    monkeypatch.setattr(cli, "run", lambda *a, **kw: "")
    monkeypatch.setattr(cli, "aws", lambda *a, **kw: "")
    with cli.ssh_opts("i-1234", "ubuntu") as opts:
        assert "-F" in opts and "/dev/null" in opts
        assert "ForwardAgent=no" in opts
        assert "ForwardX11=no" in opts
        assert "ClearAllForwardings=yes" in opts
        assert "AddKeysToAgent=no" in opts


def run_secrets(monkeypatch, *argv, value="sk-or-v1-$x`y", old_box=False):
    """Run `devbox secrets p ARGV`; return the (remote command, stdin) pairs sent to the box."""
    from devbox import cli

    calls = []

    def ssh(iid, cmd, input=None, os_user="admin"):
        calls.append((cmd, input))
        return int(old_box and cmd.startswith("grep"))

    monkeypatch.setattr(cli, "load_project", lambda name: {"repo": "o/p"})
    monkeypatch.setattr(cli, "connect", lambda name: "i-1")
    monkeypatch.setattr(cli, "ssh", ssh)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: value)
    monkeypatch.setattr("sys.argv", ["devbox", "--region", "us-east-1", "secrets", "p", *argv])
    cli.main()
    return calls


def test_secrets_custom_key(monkeypatch):
    import subprocess

    calls = run_secrets(monkeypatch, "OPENROUTER_API_KEY")
    cmd, stdin = calls[0]
    assert cmd.endswith("-o root -g ubuntu -m 0640 /dev/stdin /etc/devbox/secrets.d/OPENROUTER_API_KEY.env")
    assert all("sk-or" not in c for c, _ in calls)  # the value travels over stdin only
    assert calls[-1][0] == "sudo systemctl restart claude-rc agy-rc"
    # Sourcing the file yields the literal value: nothing in it is expanded.
    out = subprocess.run(
        ["sh", "-c", stdin + 'printf %s "$OPENROUTER_API_KEY"'], capture_output=True, text=True, check=True
    )
    assert out.stdout == "sk-or-v1-$x`y"


def test_secrets_github_token_only(monkeypatch):
    calls = run_secrets(monkeypatch, "GITHUB_TOKEN", value="ghp_x")
    assert len(calls) == 1 and "/etc/devbox/github_token" in calls[0][0] and calls[0][1] == "ghp_x"


def test_secrets_rm(monkeypatch):
    calls = run_secrets(monkeypatch, "--rm", "A_KEY", "B_TOKEN")
    files = "/etc/devbox/secrets.d/A_KEY.env /etc/devbox/secrets.d/B_TOKEN.env"
    assert calls[0][0] == f"ls -- {files} >/dev/null && sudo rm -f -- {files}"
    assert calls[-1][0] == "sudo systemctl restart claude-rc agy-rc"


def test_secrets_github_and_custom_restart_once(monkeypatch):
    import pytest

    calls = run_secrets(monkeypatch, "GITHUB_TOKEN", "A_KEY", value="ghp_x")
    assert sum("systemctl restart" in c for c, _ in calls) == 1  # setup-boot already restarts the agents
    with pytest.raises(SystemExit, match="devbox sync p"):  # the old-box check still runs
        run_secrets(monkeypatch, "GITHUB_TOKEN", "A_KEY", value="ghp_x", old_box=True)
    for bad in ("ghp x", "ghp_x!", "ghp-x"):
        with pytest.raises(SystemExit, match="GITHUB_TOKEN"):
            run_secrets(monkeypatch, "GITHUB_TOKEN", value=bad)


def test_secrets_rejects_bad_input(monkeypatch):
    import pytest

    bad_names = ("PATH", "LD_PRELOAD", "x_KEY", "A;id_KEY", "../A_KEY", "A_KEY\n", "ANTHROPIC_API_KEY",
                 "GH_TOKEN", "MODAL_X_TOKEN", "WANDB_API_KEY", "AWS_SECRET_ACCESS_KEY")  # fmt: skip
    for name in bad_names:
        with pytest.raises(SystemExit):
            run_secrets(monkeypatch, name)
    for value in ("a'b", "a\\b", "a\nB_KEY=c", "caf\u00e9"):
        with pytest.raises(SystemExit):
            run_secrets(monkeypatch, "A_KEY", value=value)
    for argv in (["--rm"], ["--rm", "GITHUB_TOKEN"], ["--list", "A_KEY"]):
        with pytest.raises(SystemExit):
            run_secrets(monkeypatch, *argv)
    with pytest.raises(SystemExit, match="devbox sync p"):
        run_secrets(monkeypatch, "A_KEY", old_box=True)


def run_network(monkeypatch, tmp_path, *argv):
    """Run `devbox network ARGV` on a copy of the policy files; return (Claude domains, agy allow rules)."""
    import json
    import shutil

    from devbox import cli

    for name in ("managed-settings.json", "agy-settings.json"):
        if not (tmp_path / name).exists():
            shutil.copy(cli.ROOT / "infra" / "scripts" / name, tmp_path / name)
    monkeypatch.setattr(cli, "SCRIPTS", tmp_path)
    monkeypatch.setattr(cli.set_domains, "__defaults__", (tmp_path,))
    monkeypatch.setattr("sys.argv", ["devbox", "--region", "us-east-1", "network", *argv])
    cli.main()
    claude, agy = (
        json.loads((tmp_path / n).read_text()) for n in ("managed-settings.json", "agy-settings.json")
    )
    return claude["sandbox"]["network"]["allowedDomains"], agy["permissions"]["allow"]


def test_network_allow_and_remove_round_trip(monkeypatch, tmp_path):
    from devbox import cli

    domains, rules = run_network(monkeypatch, tmp_path, "allow", "OpenRouter.ai", "*.openrouter.ai")
    assert domains[-2:] == ["openrouter.ai", "*.openrouter.ai"]
    assert rules.count("read_url(openrouter.ai)") == 1 and "write_file(/data/shared)" in rules
    _, rules = run_network(monkeypatch, tmp_path, "remove", "openrouter.ai")
    assert "read_url(openrouter.ai)" in rules  # the wildcard still needs it
    run_network(monkeypatch, tmp_path, "remove", "*.openrouter.ai")
    for name in ("managed-settings.json", "agy-settings.json"):  # formatting and everything else untouched
        assert (tmp_path / name).read_text() == (cli.ROOT / "infra" / "scripts" / name).read_text()


def test_network_rejects_bad_input(monkeypatch, tmp_path):
    import pytest

    for d in (
        "https://x.com",
        "x.com/a",
        "x.com:443",
        "169.254.169.254",
        "*",
        "*.com",
        "localhost",
        'x.com"]',
        "a.*",
    ):
        with pytest.raises(SystemExit):
            run_network(monkeypatch, tmp_path, "allow", d)
    for argv in (["allow"], ["remove", "not-there.com"], ["allow", "x.com", "--sync", "no-such-project"]):
        with pytest.raises(SystemExit):
            run_network(monkeypatch, tmp_path, *argv)
    assert "x.com" not in run_network(monkeypatch, tmp_path)[0]


def test_network_sync(monkeypatch, tmp_path):
    from devbox import cli

    synced = []
    monkeypatch.setattr(cli, "load_project", lambda name: {})
    monkeypatch.setattr(cli, "cmd_sync", lambda a: synced.append(a.name))
    run_network(monkeypatch, tmp_path, "allow", "openrouter.ai", "--sync", "p")
    assert synced == ["p"]


def test_network_edit_survives_brackets_in_rules(monkeypatch, tmp_path):
    import shutil

    from devbox import cli

    rule = "command(regex:make run-[0-9]+)"
    src = (cli.ROOT / "infra" / "scripts" / "agy-settings.json").read_text()
    (tmp_path / "agy-settings.json").write_text(src.replace('"allow": [', f'"allow": [\n      "{rule}",', 1))
    shutil.copy(cli.ROOT / "infra" / "scripts" / "managed-settings.json", tmp_path)
    _, rules = run_network(monkeypatch, tmp_path, "allow", "openrouter.ai")
    assert rule in rules and "read_url(openrouter.ai)" in rules
