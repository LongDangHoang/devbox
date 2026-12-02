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
