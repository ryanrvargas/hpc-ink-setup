"""ink cluster probe: read-only discovery against made-up clusters.

Each folder in tests/fixtures/clusters/ holds invented output for every
allowlisted query and discovery script. Queries still go through the real
allowlist's argument building, so a probe can only ask what the list allows.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from inkly import slurm_readonly
from inkly.discovery import environment, parsers
from inkly.discovery import probe as probe_module


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC side is Linux-only")
CLUSTERS = Path(__file__).resolve().parent / "fixtures/clusters"


_REAL_PROBE = probe_module.probe


def load_cluster(name, monkeypatch, shared=None):
    """Probe a made-up cluster; return (facts, access, calls)."""
    folder = CLUSTERS / name
    meta = json.loads((folder / "meta.json").read_text())
    calls = []

    def run_query(query):
        argv, shown = slurm_readonly.build_command(query)
        calls.append(argv)
        path = folder / f"{query}.txt"
        if not path.exists():
            return slurm_readonly.SlurmResult(query, "missing", shown_command=shown)
        text = path.read_text()
        for marker, status in (("#FAILED", "failed"), ("#TIMEOUT", "timeout")):
            if text.startswith(marker):
                return slurm_readonly.SlurmResult(query, status, shown_command=shown)
        return slurm_readonly.SlurmResult(query, "ok", text, False, shown)

    def run_shell(script, argument=None):
        assert script in environment.SCRIPTS
        calls.append(["bash", script, argument])
        if script == "module_show":
            assert environment.MODULE_ARGUMENT.fullmatch(argument)
            path = folder / "module_show" / (argument.replace("/", "__") + ".txt")
        else:
            path = folder / f"{script}.txt"
        if not path.exists():
            return environment.ShellResult(script, "failed", shown_command=script)
        return environment.ShellResult(script, "ok", path.read_text(), script)

    def fake_stat(path):
        if path not in meta["stat"]:
            raise FileNotFoundError(path)
        mode, gid = meta["stat"][path]
        return SimpleNamespace(st_mode=mode, st_gid=gid)

    monkeypatch.setattr(slurm_readonly, "_uid", lambda: "4242")
    monkeypatch.setattr(slurm_readonly, "_user_name", lambda: meta["user"])
    monkeypatch.setattr(
        environment, "_group_name", lambda gid: meta["gids"].get(str(gid))
    )
    storage = functools.partial(
        environment.storage,
        isdir=lambda path: path in meta["dirs"],
        access=lambda path, mode: path in meta["writable"],
    )
    facts, access = _REAL_PROBE(
        run_query,
        run_shell,
        shared=shared,
        identity=(meta["user"], meta["home"]),
        hostname=meta["hostname"],
        environ=meta["environ"],
        which=lambda program: None,
        stat=fake_stat,
        groups=meta["groups"],
        storage=storage,
        now=lambda: "2026-12-18T18:00:00Z",
    )
    return facts, access, calls


def partition(facts, name):
    return next(item for item in facts["partitions"] if item["name"] == name)


# --- A modern GPU cluster -----------------------------------------------------


def test_modern_gpu_cluster(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    assert facts["cluster"] == "riverbend"
    assert facts["scheduler"]["version"] == "24.11.1"
    assert facts["scheduler"]["default_mem_per_cpu_mib"] == 3900
    assert facts["scheduler"]["settings"]["JobSubmitPlugins"] == "lua"
    assert [item["name"] for item in facts["partitions"]] == [
        "bigmem",
        "cpu",
        "debug",
        "gpu",
    ]
    cpu = partition(facts, "cpu")
    assert cpu["default"] is True
    assert cpu["max_time_minutes"] == 7 * 1440
    # sinfo splits identical nodes by state; they are added back together.
    assert [node["nodes"] for node in cpu["node_types"]] == [100]
    assert cpu["node_types"][0]["features"] == ["avx512", "icelake"]
    gpu = partition(facts, "gpu")
    assert gpu["gpus_per_node"] == {"a100": 4}
    assert gpu["allow_accounts"] == ["gpu-users", "chem-lab"]
    assert gpu["partition_qos"] == "gpuqos"
    assert facts["modules"]["system"] == "lmod"
    assert facts["modules"]["listed_with"] == "lmod_spider_json"
    assert "xtb/6.7.1" in facts["modules"]["names"]
    # A module folder in the person's home is left out of shared facts.
    assert facts["modules"]["modulepath"] == [
        "/apps/modulefiles/Core",
        "/apps/modulefiles/Linux",
    ]


def test_modern_gpu_cluster_access(monkeypatch):
    _, access, _ = load_cluster("riverbend", monkeypatch)
    assert access["accounts"] == ["chem-lab"]
    assert access["accounts_from"] == "sacctmgr"
    assert access["default_account"] == "chem-lab"
    assert access["qos"] == ["gpu", "normal"]
    assert access["qos_limits"]["gpu"]["max_jobs_per_user"] == 4
    # Only the person's own QOS are kept.
    assert "long" not in access["qos_limits"]
    verdicts = {name: item["usable"] for name, item in access["partitions"].items()}
    assert verdicts == {"bigmem": "no", "cpu": "yes", "debug": "yes", "gpu": "yes"}
    assert "groups" in access["partitions"]["bigmem"]["reason"]


def test_gaussian_and_orca_are_inspected(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    gaussian = facts["programs"]["gaussian"]
    assert gaussian["default"] == "gaussian/g16.C02"
    assert gaussian["default_marked"] is True
    assert gaussian["install_dir"] == "/apps/gaussian/C02/g16"
    assert gaussian["license_group"] == "g16users"
    assert gaussian["scratch"] == "/tmp"
    assert access["gaussian_license"] is True
    orca = facts["programs"]["orca"]
    assert orca["default"] == "orca/6.0.1"
    assert orca["needs"] == ["openmpi/4.1.6"]
    assert set(facts["programs"]) == {"gaussian", "orca", "openmpi", "xtb"}


# --- An older cluster where scontrol and sacctmgr are unavailable -------------


def test_old_cluster_falls_back_to_sinfo_and_sshare(monkeypatch):
    facts, access, _ = load_cluster("oldiron", monkeypatch)
    assert facts["scheduler"]["version"] == "20.11.9"
    # No ClusterName from scontrol: the name comes from the host name.
    assert facts["cluster"] == "oldiron"
    normal = partition(facts, "normal")
    assert normal["default"] is True
    assert normal["rules_known"] is False
    assert normal["max_time_minutes"] == 3 * 1440
    assert normal["node_types"][0]["threads_per_core"] == 2
    assert access["accounts"] == ["oldiron-lab"]
    assert access["accounts_from"] == "sshare"
    assert access["default_account"] is None
    assert {item["usable"] for item in access["partitions"].values()} == {"unknown"}
    checks = {gap["check"] for gap in facts["unavailable"]}
    assert {"cluster_config", "partition_rules"} <= checks
    personal = {gap["check"] for gap in access["unavailable"]}
    assert {"my_associations", "my_default_account", "qos_limits"} <= personal


def test_old_cluster_tcl_modules_and_open_gaussian(monkeypatch):
    facts, access, _ = load_cluster("oldiron", monkeypatch)
    assert facts["modules"]["system"] == "environment-modules"
    assert facts["modules"]["names"] == [
        "dot",
        "g09/D.01",
        "g09/E.01",
        "module-git",
        "null",
        "openmpi/3.1.6",
    ]
    gaussian = facts["programs"]["gaussian"]
    assert gaussian["default"] == "g09/D.01"
    assert gaussian["others_can_use"] is True
    assert gaussian["license_group"] is None
    assert "gaussian_license" not in access
    assert facts["storage_conventions"] == ["/scratch/{user}", "/tmp"]


# --- A mid-size cluster: terse spider, SMT, license group, one partition -----


def test_terse_spider_and_guessed_default(monkeypatch):
    facts, _, calls = load_cluster("coralreef", monkeypatch)
    assert facts["modules"]["listed_with"] == "module_spider"
    gaussian = facts["programs"]["gaussian"]
    assert gaussian["default_marked"] is False
    assert ["bash", "module_show", gaussian["default"]] in calls


def test_account_limited_to_one_partition(monkeypatch):
    facts, access, _ = load_cluster("coralreef", monkeypatch)
    assert access["partitions"]["short"]["usable"] == "yes"
    assert access["partitions"]["general"]["usable"] == "no"
    assert "other partitions" in access["partitions"]["general"]["reason"]
    assert access["associations"][0]["max_wall_minutes"] == 240
    assert partition(facts, "general")["node_types"][0]["threads_per_core"] == 2
    assert facts["scheduler"]["default_mem_per_cpu_mib"] is None


# --- A small cluster: no modules, mixed nodes, down and root-only partitions --


def test_small_cluster(monkeypatch):
    facts, access, _ = load_cluster("sandbar", monkeypatch)
    assert facts["modules"]["system"] is None
    assert facts["programs"] == {}
    main = partition(facts, "main")
    assert sorted((node["cpus"], node["nodes"]) for node in main["node_types"]) == [
        (32, 10),
        (64, 6),
    ]
    assert partition(facts, "old")["max_time_minutes"] is None
    verdicts = access["partitions"]
    assert verdicts["main"]["usable"] == "no"  # the person's only QOS is denied
    assert verdicts["old"] == {"usable": "yes", "reason": "partition is not up"}
    assert verdicts["admin"]["usable"] == "no"
    assert any(gap["check"] == "modules" for gap in facts["unavailable"])


# --- Privacy and safety --------------------------------------------------------


@pytest.mark.parametrize("name", ["riverbend", "oldiron", "coralreef", "sandbar"])
def test_cluster_facts_never_name_the_person(monkeypatch, name):
    facts, access, _ = load_cluster(name, monkeypatch)
    meta = json.loads((CLUSTERS / name / "meta.json").read_text())
    text = json.dumps(facts)
    assert meta["home"] not in text
    assert f'"{meta["user"]}"' not in text and f"/{meta['user']}" not in text
    assert "accounts" not in facts and "groups" not in facts
    # The person's own record stays private, and keeps only groups that matter.
    assert set(access["groups"]) <= set(meta["groups"])


@pytest.mark.parametrize("name", ["riverbend", "oldiron", "coralreef", "sandbar"])
def test_every_command_is_allowlisted_and_read_only(monkeypatch, name):
    _, _, calls = load_cluster(name, monkeypatch)
    for call in calls:
        if call[0] == "bash":
            continue
        program = call[0]
        assert program in slurm_readonly.READ_ONLY_PROGRAMS
        if program in slurm_readonly.READ_ONLY_SUBCOMMANDS:
            words = [arg for arg in call[1:] if not arg.startswith("-")]
            assert words[0] == "show"


def test_module_names_are_checked_before_any_shell_runs(monkeypatch):
    monkeypatch.setattr(
        environment.subprocess,
        "run",
        lambda *a, **k: pytest.fail("shell must not run"),
    )
    for bad in ["x; rm -rf ~", "$(id)", "-rf", "", "a b"]:
        with pytest.raises(ValueError):
            environment.run_login_shell("module_show", bad)
    with pytest.raises(ValueError):
        environment.run_login_shell("module_avail", "extra")
    with pytest.raises(ValueError):
        environment.run_login_shell("rm -rf ~")


def test_login_shell_output_is_cut_to_the_markers(monkeypatch):
    def fake_run(argv, **kwargs):
        assert argv[1:4] == ["-lc", environment.SCRIPTS["module_show"], "inkly-probe"]
        assert argv[4] == "orca/6.0.1" and kwargs["shell"] is False
        kwargs["stdout"].write(
            b'Welcome to the cluster!\n__INKLY_BEGIN__\nload("openmpi")\n'
            b"\n__INKLY_END__\nbye\n"
        )

    monkeypatch.setattr(environment.shutil, "which", lambda name: "/bin/bash")
    monkeypatch.setattr(environment.subprocess, "run", fake_run)
    result = environment.run_login_shell("module_show", "orca/6.0.1")
    assert result.ok
    assert result.output == 'load("openmpi")\n'
    assert result.shown_command == "bash -lc 'module show orca/6.0.1'"


# --- Parsers -------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("7-00:00:00", 10080),
        ("1:00:00", 60),
        ("30:00", 30),
        ("45", 45),
        ("2-12", 2 * 1440 + 12 * 60),
        ("1-06:30", 1440 + 6 * 60 + 30),
        ("00:00:30", 1),
        ("UNLIMITED", None),
        ("infinite", None),
        ("n/a", None),
        ("bad", None),
    ],
)
def test_slurm_times(text, expected):
    assert parsers.minutes(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("gpu:a100:4(S:0-1)", [{"name": "gpu", "type": "a100", "count": 4}]),
        (
            "gpu:v100:2(S:0,1),gpu:a40:1",
            [
                {"name": "gpu", "type": "v100", "count": 2},
                {"name": "gpu", "type": "a40", "count": 1},
            ],
        ),
        ("gpu:2", [{"name": "gpu", "type": None, "count": 2}]),
        ("(null)", []),
    ],
)
def test_gres(text, expected):
    assert parsers.gres(text) == expected


def test_memory():
    assert parsers.memory_mib("192000+") == 192000
    assert parsers.memory_mib("4G") == 4096
    assert parsers.memory_mib("UNLIMITED") is None
    assert parsers.memory_mib("0") is None


def test_module_show_reads_lua_and_tcl():
    lua = parsers.module_show(
        'setenv("g16root","/x")\nprepend_path("PATH","/x/g16:/x/bsd")\n'
        'depends_on("openmpi/4.1")\nprereq("cuda")\n'
    )
    assert lua == {
        "environment": {"g16root": "/x"},
        "paths": ["/x/g16", "/x/bsd"],
        "needs": ["openmpi/4.1", "cuda"],
    }
    tcl = parsers.module_show(
        "setenv          g09root /opt/g09\nprepend-path    PATH /opt/g09/g09\n"
        "module load openmpi/3.1\nmodule unload foo\nprereq intel\n"
    )
    assert tcl == {
        "environment": {"g09root": "/opt/g09"},
        "paths": ["/opt/g09/g09"],
        "needs": ["openmpi/3.1", "intel"],
    }


def test_cluster_slug():
    assert probe_module.cluster_slug({"ClusterName": "Coral Reef"}, "x") == "coral-reef"
    assert probe_module.cluster_slug({}, "login3.bluewave.edu") == "bluewave"
    assert probe_module.cluster_slug({}, "cuttlefish2") == "cuttlefish"


def test_fingerprint_ignores_home_module_folders_and_order():
    parts = [{"name": "a", "max_time_minutes": 60, "node_types": []}]
    first = probe_module.fingerprint("23.02", parts, ["/sys", "/home/x/m"], "/home/x")
    second = probe_module.fingerprint("23.02", parts, ["/sys"], "/home/y")
    assert first == second
    assert probe_module.fingerprint("23.11", parts, ["/sys"], "/home/x") != first


@pytest.mark.parametrize(
    "name, expected",
    [
        ("riverbend", ["g16users"]),
        ("coralreef", []),
        ("oldiron", []),
        ("sandbar", []),
    ],
)
def test_only_the_groups_that_matter_are_kept(monkeypatch, name, expected):
    facts, access, _ = load_cluster(name, monkeypatch)
    meta = json.loads((CLUSTERS / name / "meta.json").read_text())
    assert access["groups"] == expected
    # Their own name and unrelated groups are not saved.
    assert meta["user"] not in access["groups"]
    assert "chem" not in access["groups"]
    # The license check still uses every group they belong to.
    if name == "riverbend":
        assert access["gaussian_license"] is True


def test_a_group_a_partition_is_limited_to_is_kept_when_you_belong_to_it(monkeypatch):
    original = json.loads((CLUSTERS / "riverbend" / "meta.json").read_text())
    original["groups"].append("bigmem-users")
    real_loads = json.loads

    def loads(text, *args, **kwargs):
        data = real_loads(text, *args, **kwargs)
        if isinstance(data, dict) and data.get("user") == "alice":
            data["groups"] = original["groups"]
        return data

    monkeypatch.setattr(json, "loads", loads)
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    assert access["groups"] == ["bigmem-users", "g16users"]
    assert access["partitions"]["bigmem"]["usable"] == "yes"
