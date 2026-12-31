"""ORCA inputs, scripts and results. No real ORCA, Slurm or cluster is used."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess

import pytest

if os.name != "posix":
    pytest.skip("The HPC side runs on Linux", allow_module_level=True)

from inkly.discovery import cli, store
from inkly.gaussian import job_insights, script_revision, tensor
from inkly.orca import install as orca_install
from inkly.orca import job as orca_job
from inkly.orca import orca_input
from inkly.orca.sbatch import OrcaInstall, generate_sbatch

WATER = b"""! B3LYP def2-SVP Opt
%maxcore 2000
%pal nprocs 4 end
* xyz 0 1
O 0.0 0.0 0.0
H 0.0 0.0 0.96
H 0.9 0.0 -0.2
*
"""
MINIMAL = b"! HF STO-3G\n* xyz 0 1\nHe 0 0 0\n*\n"


# Reading and setting resources --------------------------------------------


@pytest.mark.parametrize(
    ("text", "processes", "maxcore", "steps"),
    [
        (WATER, 4, 2000, 1),
        (MINIMAL, 1, orca_input.DEFAULT_MAXCORE_MB, 1),
        (b"! PAL8 HF\n%MaxCore 500\n*xyz 0 1\nHe 0 0 0\n*\n", 8, 500, 1),
        (
            b"%pal\r\n  nprocs = 6\r\nend\r\n! HF\r\n* xyz 0 1\r\nHe 0 0 0\r\n*\r\n",
            6,
            4096,
            1,
        ),
        # Commented settings don't count.
        (
            b"! HF # PAL8\n# %maxcore 9\n#%pal nprocs 2 end#\n*xyz 0 1\nHe 0 0 0\n*\n",
            1,
            4096,
            1,
        ),
        # The basis "def2/J" and a molecule called PAL2 are not settings or files.
        (
            b'! HF\n%basis newauxgto C "def2/J" end end\n*xyz 0 1\nHe 0 0 0\n*\n',
            1,
            4096,
            1,
        ),
        (
            WATER
            + b"$new_job\n! B3LYP Freq PAL4\n%maxcore 2000\n* xyz 0 1\nHe 0 0 0\n*\n",
            4,
            2000,
            2,
        ),
        (
            WATER + b"$new_job\n! HF PAL2\n%maxcore 100\n* xyz 0 1\nHe 0 0 0\n*\n",
            None,
            None,
            2,
        ),
    ],
)
def test_reads_what_an_input_asks_for(text, processes, maxcore, steps):
    asked = orca_input.read(text)
    assert (asked.processes, asked.maxcore_mb, asked.steps) == (
        processes,
        maxcore,
        steps,
    )


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (b"! HF\n* xyzfile 0 1 water.xyz\n", "another file"),
        (b'! HF MORead\n%moinp "old.gbw"\n*xyz 0 1\nHe 0 0 0\n*\n', "another file"),
        (
            b'! Opt\n%geom inhess read InHessName "a.hess" end\n*xyz 0 1\n*\n',
            "another file",
        ),
        (b'! HF\n%base "other"\n*xyz 0 1\nHe 0 0 0\n*\n', "%base"),
        (b"! HF PAL2\n%pal nprocs 4 end\n*xyz 0 1\nHe 0 0 0\n*\n", "two different"),
        (b"! HF\n%pal nprocs 0 end\n*xyz 0 1\nHe 0 0 0\n*\n", "at least 1"),
        (b"! HF\n", "no coordinates"),
        (b"* xyz 0 1\nHe 0 0 0\n*\n", "keyword line"),
        (b"! HF\x00\n", "NUL"),
        (b"\xff\xfe", "UTF-8"),
    ],
)
def test_refuses_inputs_it_cannot_run_faithfully(text, reason):
    with pytest.raises(ValueError, match=reason):
        orca_input.read(text)


@pytest.mark.parametrize(
    "text",
    [
        WATER,
        MINIMAL,
        b"! PAL8 HF\n*xyz 0 1\nHe 0 0 0\n*\n",
        WATER + b"$new_job\n! HF PAL2\n%maxcore 100\n* xyz 0 1\nHe 0 0 0\n*\n",
    ],
)
@pytest.mark.parametrize("processes", [1, 12])
def test_the_copy_that_runs_has_the_chosen_resources(text, processes):
    result = orca_input.with_resources(text, processes, 777)
    asked = orca_input.read(result)
    assert (asked.processes, asked.maxcore_mb) == (processes, 777)
    assert asked.steps == orca_input.read(text).steps
    assert b"He 0 0 0" in result or b"O 0.0 0.0 0.0" in result


def test_unchanged_resources_leave_the_input_unchanged():
    assert orca_input.with_resources(WATER, 4, 2000) == WATER


def test_slurm_memory_covers_every_process_with_headroom():
    summary = orca_job.resources(orca_input.read(WATER), {"hours": 2})
    assert summary["cpus"] == 4 and summary["gaussian_memory_mb"] == 8000
    assert summary["slurm_memory_mib"] == 10667  # 8000 / 0.75, rounded up.

    chosen = orca_job.resources(orca_input.read(WATER), {"cpus": 8, "memory_mib": 8192})
    assert chosen["maxcore_mb"] == 768 and chosen["cpus_source"] == "explicit override"


def test_process_groups_are_not_changed_from_outside():
    text = WATER.replace(b"nprocs 4", b"nprocs 4 nprocs_group 2")
    asked = orca_input.read(text)
    assert asked.processes == 4 and asked.grouped
    assert orca_job.resources(asked, {"cpus": 4})["cpus"] == 4
    with pytest.raises(ValueError, match="nprocs_group"):
        orca_job.resources(asked, {"cpus": 8})


@pytest.mark.parametrize("request_", [{"cpus": 0}, {"cpus": True}, {"memory_mib": 1}])
def test_unusable_resources_are_refused(request_):
    with pytest.raises(ValueError):
        orca_job.resources(orca_input.read(WATER), request_)


# The generated script -----------------------------------------------------


def script(install, name="water.inp", **changes):
    values = {
        "processes": 4,
        "memory_mib": 10667,
        "hours": 2,
        "partition": "short",
        "scratch_template": "/scratch/{user}",
        "input_sha256": "a" * 64,
        "run_sha256": "b" * 64,
    }
    return generate_sbatch(name, install, **{**values, **changes})


def test_script_asks_slurm_for_one_task_per_process():
    text = script(OrcaInstall(("openmpi/4.1.6", "orca/6.0.1")), account="chem")
    options, unreadable = script_revision.directives(text)
    assert options["ntasks"] == "4" and options["cpus-per-task"] == "1"
    assert options["mem"] == "10667M" and options["account"] == "chem"
    assert options["time"] == "2:00:00" and not unreadable
    assert script_revision.script_resources(options)["cpus"] == 4
    assert "ORCA_MODULES=(openmpi/4.1.6 orca/6.0.1)" in text
    assert subprocess.run(["bash", "-n"], input=text, text=True).returncode == 0


@pytest.mark.parametrize(
    "make",
    [
        lambda: OrcaInstall(("orca; rm -rf ~",)),
        lambda: OrcaInstall(()),
        lambda: OrcaInstall((), "orca"),
        lambda: OrcaInstall((), "/opt/../etc/orca"),
        lambda: OrcaInstall((), "/opt/$(id)/orca"),
        lambda: script(OrcaInstall(("orca",)), name="../x.inp"),
        lambda: script(OrcaInstall(("orca",)), name="slurm-12.inp"),
        lambda: script(OrcaInstall(("orca",)), partition="a b"),
        lambda: script(OrcaInstall(("orca",)), scratch_template="/tmp/$(id)/{user}"),
        lambda: script(OrcaInstall(("orca",)), hours=0),
    ],
)
def test_unsafe_values_never_reach_a_script(make):
    with pytest.raises(ValueError):
        make()


# The endpoint, with a stand-in ORCA that really runs the script -----------


ORCA = """#!/bin/bash
echo "started as $0"
grep -i -E "nprocs|maxcore" "$1"
echo data > "${1%.inp}.gbw"
echo tmp > "${1%.inp}.tmp"
"""
NORMAL = 'echo "             ****ORCA TERMINATED NORMALLY****"\n'
FAILED = 'echo "ORCA finished by error termination in SCF"\nexit 0\n'


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    """A home folder, a scratch folder and a personal ORCA in it."""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    folder = tmp_path / "orca_6"
    folder.mkdir()
    for name, body in (("orca", ORCA + NORMAL), ("orca_2mkl", "#!/bin/bash\n")):
        (folder / name).write_text(body)
        (folder / name).chmod(0o755)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "mpirun").write_text("#!/bin/bash\n")
    (tools / "mpirun").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    profile = {
        "name": "Riverbend",
        "software": {
            "gaussian": {
                "slurm": {"verified_partition": "general"},
                "scratch_template": f"{tmp_path}/scratch/{{user}}",
            }
        },
    }
    monkeypatch.setattr(tensor, "resolve_cluster_profile", lambda: profile)
    state = {"answers": {}, "calls": []}

    def scheduler(args, directory):
        state["calls"].append(args)
        code, out, err = state["answers"].get(args[0], (0, "", ""))
        return subprocess.CompletedProcess(args, code, out, err)

    monkeypatch.setattr(tensor, "_scheduler", scheduler)
    state.update(home=home, folder=folder, root=home / ".inkly" / "tensor")
    return state


BUNDLE = "a" * 32


def ask(action, cluster, **request):
    return tensor.handle({"action": action, "bundle": BUNDLE, **request})


def prepare(cluster, data=WATER, **changes):
    return ask(
        "prepare",
        cluster,
        name="water.inp",
        data=base64.b64encode(data).decode(),
        hours=2,
        **changes,
    )


def run_script(cluster):
    directory = cluster["root"] / BUNDLE
    environment = {key: os.environ[key] for key in ("PATH", "HOME")}
    # Not a login shell, so this machine's own profile stays out of the test.
    return subprocess.run(
        ["bash", "job.sbatch"],
        cwd=directory,
        env=environment,
        capture_output=True,
        text=True,
    )


def finish(cluster):
    ask("submit", cluster, confirm=True, confirm_first_run=True)
    cluster["answers"]["sacct"] = (0, "77|COMPLETED|0:0\n", "")


def own_copy(cluster):
    orca_install.remember(orca_install.check(str(cluster["folder"])))


def test_an_orca_job_goes_from_input_to_verified_result(cluster):
    own_copy(cluster)
    prepared = prepare(cluster, cpus=2)
    directory = cluster["root"] / BUNDLE

    assert prepared["program"] == "orca" and prepared["first_run"] is True
    assert prepared["resources"]["cpus"] == 2
    assert (directory / "water.inp").read_bytes() == WATER
    assert ["sbatch", "--test-only"] == cluster["calls"][0][:2]
    with pytest.raises(ValueError, match="first ORCA job"):
        ask("submit", cluster, confirm=True)

    cluster["answers"]["sbatch"] = (0, "77\n", "")
    finish(cluster)
    ran = run_script(cluster)
    assert ran.returncode == 0, ran.stderr
    result = ask("fetch", cluster)
    text = base64.b64decode(result["data"]).decode()
    assert result["name"] == "water.out"
    assert f"started as {cluster['folder']}/orca" in text  # The full path.
    assert "nprocs 2" in text and "%maxcore" in text
    assert (directory / "water.gbw").exists() and not (directory / "water.tmp").exists()
    # Its own temporary folder is gone, and this copy counts as having run.
    scratch = next((cluster["home"].parent / "scratch").iterdir())
    assert list(scratch.iterdir()) == []
    assert store.load_recipes("riverbend")["programs"]["orca"]["level"] == "ran"


def test_a_failed_run_is_not_returned_and_says_why(cluster):
    (cluster["folder"] / "orca").write_text(ORCA + FAILED)
    own_copy(cluster)
    prepare(cluster)
    cluster["answers"]["sbatch"] = (0, "77\n", "")
    finish(cluster)
    ran = run_script(cluster)
    # ORCA itself said 0; the script still reports the failure to Slurm.
    assert ran.returncode == 1 and "did not finish normally" in ran.stderr
    with pytest.raises(ValueError, match="incomplete or reports an error"):
        ask("fetch", cluster)

    cluster["answers"]["sacct"] = (0, "77|FAILED|1:0|None|Unknown|00:01\n", "")
    details = job_insights.job_details(cluster["root"], BUNDLE, tensor._scheduler)
    assert details["program"] == "orca" and details["logs"][0]["name"] == "water.out"
    assert "error termination in SCF" in details["gaussian_error"]


def test_the_script_refuses_a_changed_input_and_the_screen_reader(cluster):
    own_copy(cluster)
    prepare(cluster)
    (cluster["folder"] / "orca_2mkl").unlink()
    ran = run_script(cluster)
    assert ran.returncode == 1 and "not the ORCA quantum chemistry" in ran.stderr

    run_copy = cluster["root"] / BUNDLE / orca_job.RUN_NAME
    run_copy.write_bytes(b"! something else\n")
    (cluster["root"] / BUNDLE / "water.out").unlink()
    assert run_script(cluster).returncode != 0
    with pytest.raises(ValueError, match="changed"):
        ask("submit", cluster, confirm=True, confirm_first_run=True)


def test_a_script_slurm_refuses_leaves_nothing_behind(cluster):
    own_copy(cluster)
    cluster["answers"]["sbatch"] = (1, "", "sbatch: error: Invalid partition")
    with pytest.raises(ValueError, match="Invalid partition"):
        prepare(cluster)
    assert not (cluster["root"] / BUNDLE).exists()


def test_without_orca_the_message_says_what_to_do(cluster):
    with pytest.raises(ValueError, match="ink cluster orca"):
        prepare(cluster)


def test_the_module_found_by_discovery_is_used_with_what_it_needs():
    facts = {
        "programs": {"orca": {"default": "orca/6.0.1", "needs": ["openmpi/4.1.6"]}}
    }
    found = orca_install.find(facts)
    assert found.modules == ("openmpi/4.1.6", "orca/6.0.1") and not found.executable


def test_a_discovered_cluster_places_the_job_by_its_size(cluster, monkeypatch):
    own_copy(cluster)
    monkeypatch.setattr(tensor, "resolve_cluster_profile", lambda: None)
    facts = {
        "cluster": "elsewhere",
        "scheduler": {"supported": True},
        "partitions": [
            {"name": "tiny", "default": True, "max_cpus_per_node": 2},
            {"name": "big", "max_time_minutes": 600},
        ],
    }
    access = {
        "storage": [{"exists": True, "writable": True, "template": "/scratch/{user}"}]
    }
    monkeypatch.setattr(tensor.discovery_store, "load", lambda: (facts, access))
    prepared = prepare(cluster)
    assert prepared["cluster_basis"]["partition"] == "big"
    assert prepared["cluster_basis"]["cluster"] == "elsewhere"

    monkeypatch.setattr(tensor.discovery_store, "load", lambda: (None, None))
    with pytest.raises(ValueError, match="ink cluster probe"):
        tensor.handle(
            {
                "action": "prepare",
                "bundle": "b" * 32,
                "name": "water.inp",
                "data": base64.b64encode(WATER).decode(),
            }
        )


def test_an_edited_script_is_compared_as_an_orca_script(cluster):
    own_copy(cluster)
    prepared = prepare(cluster)
    text = prepared["script"].replace("--ntasks=4", "--ntasks=2")
    reply = ask(
        "revise_script", cluster, script=text, expected_sha256=prepared["script_sha256"]
    )
    assert reply["script_resources"]["cpus"] == 2
    warned = " ".join(reply["warnings"])
    assert "starts 4 ORCA processes" in warned and "Gaussian" not in warned


# Naming your own copy -----------------------------------------------------


def test_command_line_saves_shows_and_forgets_your_copy(cluster, capsys):
    assert cli.main(["orca", str(cluster["folder"]), "--module", "openmpi/4.1.6"]) == 0
    assert str(cluster["folder"] / "orca") in capsys.readouterr().out
    saved = json.loads((orca_install.programs_dir() / "orca.json").read_text())
    assert saved["modules"] == ["openmpi/4.1.6"]
    assert cli.main(["orca"]) == 0 and "openmpi/4.1.6" in capsys.readouterr().out
    assert cli.main(["orca", "--forget"]) == 0
    assert (cluster["folder"] / "orca").exists()
    assert cli.main(["orca"]) == 1
    assert "not found" in capsys.readouterr().err


def test_a_copy_others_can_change_or_that_is_not_orca_is_refused(cluster):
    program = cluster["folder"] / "orca"
    program.chmod(0o757)
    with pytest.raises(ValueError, match="can change"):
        orca_install.check(str(program))
    program.chmod(0o755)
    (cluster["folder"] / "orca_2mkl").unlink()
    with pytest.raises(ValueError, match="not the ORCA"):
        orca_install.check(str(program))
    with pytest.raises(ValueError, match="No runnable"):
        orca_install.check("/nowhere/orca")
