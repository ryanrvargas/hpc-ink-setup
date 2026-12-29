"""ink cluster probe and ink cluster show: the command line and saved results."""

from __future__ import annotations

import json
import os

import pytest

from inkly import slurm_readonly
from inkly.discovery import cli, store
from inkly.discovery import probe as probe_module
from tests.test_cluster_probe import load_cluster


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC side is Linux-only")


@pytest.mark.parametrize("program,label", [("qstat", "PBS or Torque"), ("bsub", "LSF")])
def test_other_schedulers_are_named_and_nothing_else_runs(monkeypatch, program, label):
    calls = []

    def run_query(query):
        calls.append(query)
        return slurm_readonly.SlurmResult(query, "missing", shown_command=query)

    def run_shell(*args):
        raise AssertionError("no module checks without Slurm")

    facts, access = probe_module.probe(
        run_query,
        run_shell,
        identity=("eve", "/home/eve"),
        hostname="login.other.example",
        which=lambda name: f"/usr/bin/{name}" if name == program else None,
        now=lambda: "2026-12-18T18:00:00Z",
    )
    assert calls == ["slurm_version"]
    assert facts["scheduler"] == {
        "type": "unsupported",
        "detected": [label],
        "supported": False,
    }
    assert "partitions" not in facts and "accounts" not in access
    assert "not support" in cli.summary(facts, access)


def test_dry_run_lists_every_command_without_running_anything(monkeypatch, capsys):
    monkeypatch.setattr(slurm_readonly, "_user_name", lambda: "alice")
    monkeypatch.setattr(
        probe_module, "probe", lambda *a, **k: pytest.fail("probe must not run")
    )
    assert cli.main(["probe", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "scontrol show config" in output
    assert 'sacctmgr --parsable2 show associations where "user=$USER"' in output
    assert "module -t avail" in output
    assert "alice" not in output


def test_save_and_show(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    facts_path, access_path = store.save(facts, access, "login1.riverbend.example.edu")
    assert facts_path == tmp_path / ".inkly/cluster/riverbend.json"
    for path in (facts_path, access_path, facts_path.parent / "hosts.json"):
        assert path.stat().st_mode & 0o777 == 0o600
    assert facts_path.parent.stat().st_mode & 0o777 == 0o700
    loaded = store.load(hostname="LOGIN1.riverbend.example.edu")
    assert loaded == (facts, access)

    monkeypatch.setattr(store.socket, "getfqdn", lambda: "login1.riverbend.example.edu")
    assert cli.main(["show"]) == 0
    output = capsys.readouterr().out
    assert "Cluster: riverbend (Slurm 24.11.1)" in output
    assert "gpu  max 2-00:00:00  8 x 48 CPUs, 500 GiB, 4 a100  -> yes" in output
    assert "bigmem" in output and "none of your groups is allowed" in output
    assert "license group g16users (you are a member)" in output
    assert "orca: orca/6.0.1 (2 versions), needs openmpi/4.1.6" in output


def test_show_without_a_saved_check(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["show"]) == 1
    assert "ink cluster probe" in capsys.readouterr().err


def test_a_symlinked_result_is_not_read(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    facts, access, _ = load_cluster("sandbar", monkeypatch)
    facts_path, _ = store.save(facts, access, "sandbar.example.net")
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(json.dumps({"cluster": "fake"}))
    facts_path.unlink()
    facts_path.symlink_to(elsewhere)
    assert store.load("sandbar")[0] is None


def test_restricted_account_commands_are_explained(monkeypatch):
    facts, access, _ = load_cluster("oldiron", monkeypatch)
    reasons = {gap["check"]: gap["reason"] for gap in access["unavailable"]}
    assert "may not let users see this" in reasons["my_associations"]
    text = cli.summary(facts, access)
    assert "your accounts and QOS: `sacctmgr` failed" in text
    assert "partition rules (who may use each partition)" in text


def test_summary_shows_limits_on_a_job_s_share_of_a_node(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    plain = cli.summary(facts, access)
    assert "per node" not in plain
    capped = next(item for item in facts["partitions"] if item["name"] == "debug")
    capped["max_cpus_per_node"] = 16
    capped["max_mem_per_node_mib"] = 64125
    line = next(
        row for row in cli.summary(facts, access).splitlines() if "  debug" in row
    )
    assert "at most 16 CPUs and 63 GiB per node" in line
    capped["max_mem_per_node_mib"] = None
    line = next(
        row for row in cli.summary(facts, access).splitlines() if "  debug" in row
    )
    assert "at most 16 CPUs per node" in line


def test_summary_says_when_a_program_is_not_installed(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    facts["programs"].pop("orca", None)
    text = cli.summary(facts, access)
    assert "  orca: not found" in text
    assert "gaussian: not found" not in text
    facts["programs"].pop("gaussian")
    assert "  gaussian: not found" in cli.summary(facts, access)
    facts["modules"]["system"] = None
    assert "not found" not in cli.summary(facts, access)


def test_ink_routes_cluster_without_loading_the_model(monkeypatch, capsys):
    from inkly import ink_core

    monkeypatch.setattr(ink_core, "InklyRuntime", None)
    monkeypatch.setattr(ink_core, "_load_config", lambda: pytest.fail("no config"))
    monkeypatch.setattr(slurm_readonly, "_user_name", lambda: "alice")
    monkeypatch.setattr(ink_core.sys, "argv", ["ink", "cluster", "probe", "--dry-run"])
    assert ink_core.main() == 0
    assert "sinfo --version" in capsys.readouterr().out


# --- ink cluster sync -----------------------------------------------------------


def run_sync(monkeypatch, tmp_path, cluster="riverbend", arguments=()):
    """Run ``ink cluster sync`` against a made-up cluster and a temporary share."""
    from inkly.discovery import shared

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(shared.ROOT_VARIABLE, str(tmp_path / "public"))
    calls = []

    def fake_probe(*, shared=None, **_ignored):
        facts, access, seen = load_cluster(cluster, monkeypatch, shared=shared)
        calls.append(seen)
        return facts, access

    monkeypatch.setattr(probe_module, "probe", fake_probe)
    return cli.main(["sync", *arguments]), calls


def test_sync_runs_a_full_check_then_shares_the_module_list(
    monkeypatch, tmp_path, capsys
):
    assert run_sync(monkeypatch, tmp_path)[0] == 0
    output = capsys.readouterr().out
    assert "No usable shared list" in output
    assert "Left the module list in" in output
    written = list((tmp_path / "public/riverbend").glob("u-*.json"))
    assert len(written) == 1
    text = written[0].read_text()
    for private in ("gpu-users", "chem-lab", "gpuqos"):
        assert private not in text
    assert (tmp_path / "home/.inkly/cluster/riverbend.json").exists()


def test_sync_reuses_the_list_next_time_and_saves_no_trace_of_it(
    monkeypatch, tmp_path, capsys
):
    run_sync(monkeypatch, tmp_path)
    capsys.readouterr()
    code, calls = run_sync(monkeypatch, tmp_path)
    assert code == 0
    assert "Used the module list from the shared folder" in capsys.readouterr().out
    assert not [c for c in calls[0] if c[:2] == ["bash", "lmod_spider_json"]]
    saved = json.loads((tmp_path / "home/.inkly/cluster/riverbend.json").read_text())
    assert "shared" not in saved


def test_sync_no_share_writes_nothing(monkeypatch, tmp_path, capsys):
    assert run_sync(monkeypatch, tmp_path, arguments=["--no-share"])[0] == 0
    assert not (tmp_path / "public").exists()
    assert "Left the module list" not in capsys.readouterr().out


def test_sync_says_why_when_it_cannot_share(monkeypatch, tmp_path, capsys):
    root = tmp_path / "public"
    root.mkdir()
    root.chmod(0o777)
    assert run_sync(monkeypatch, tmp_path)[0] == 0
    assert "Not shared:" in capsys.readouterr().out
    assert not (root / "riverbend").exists()


def test_sync_dry_run_lists_what_it_reads_and_writes(monkeypatch, tmp_path, capsys):
    from inkly.discovery import shared

    monkeypatch.setenv(shared.ROOT_VARIABLE, str(tmp_path / "public"))
    monkeypatch.setattr(
        probe_module, "probe", lambda *a, **k: pytest.fail("probe must not run")
    )
    assert cli.main(["sync", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "module -t avail" in output
    assert str(tmp_path / "public") in output
    assert "no accounts, qos, groups" in output.lower()
    assert not (tmp_path / "public").exists()


def test_sync_json_reports_what_happened(monkeypatch, tmp_path, capsys):
    assert run_sync(monkeypatch, tmp_path, arguments=["--json"])[0] == 0
    data = json.loads(capsys.readouterr().out)
    assert data["used"] is False
    assert data["shared"]["status"] == "published"
    assert "shared" not in data["cluster"]
