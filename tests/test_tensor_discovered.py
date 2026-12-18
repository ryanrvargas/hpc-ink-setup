"""Preparing and submitting on a cluster known only through ``ink cluster probe``."""

from __future__ import annotations

import base64
import copy
import json
import os
import subprocess

import pytest

from inkly.discovery import store
from inkly.gaussian import tensor
from tests.test_cluster_probe import load_cluster
from tests.test_tensor_endpoint import INPUT


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC endpoint is Linux-only")


def request_for(bundle="c" * 32, **extra):
    return {
        "action": "prepare",
        "bundle": bundle,
        "name": "sample_1.gjf",
        "data": base64.b64encode(INPUT).decode(),
        "cpus": 4,
        "memory_mib": 8192,
        "hours": 6,
        **extra,
    }


@pytest.fixture
def discovered(tmp_path, monkeypatch):
    """A cluster with no bundled profile whose probe result was saved."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    monkeypatch.setattr(tensor, "resolve_cluster_profile", lambda: None)
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    store.save(facts, access, hostname="login1.riverbend.example.edu")
    return tmp_path / "bundles", facts, access


def test_a_probed_cluster_prepares_a_first_run(discovered):
    root, facts, _ = discovered
    result = tensor.handle(request_for(), root)
    assert "#SBATCH --partition=cpu\n" in result["script"]
    assert "--account" not in result["script"] and "--qos" not in result["script"]
    assert "GAUSSIAN_MODULE=gaussian/g16.C02" in result["script"]
    assert result["first_run"] is True
    basis = result["cluster_basis"]
    assert basis["source"] == "discovered" and basis["cluster"] == "riverbend"
    assert basis["partition"] == "cpu"
    assert basis["account"] is None and basis["qos"] is None
    assert basis["module_is_cluster_default"] is True
    assert basis["partition_rules_known"] is True
    directory = root / ("c" * 32)
    saved = json.loads((directory / "receipt.json").read_text())
    assert saved["first_run"] is True and saved["cluster_basis"] == basis
    syntax = subprocess.run(["bash", "-n", str(directory / "job.sbatch")])
    assert syntax.returncode == 0


def test_the_first_run_needs_its_own_confirmation(discovered, monkeypatch):
    root, _, _ = discovered
    tensor.handle(request_for(), root)
    calls = []

    def scheduler(args, directory):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "4242;local\n", "")

    monkeypatch.setattr(tensor, "_scheduler", scheduler)
    submit = {"bundle": "c" * 32, "action": "submit"}
    with pytest.raises(ValueError, match="confirmation"):
        tensor.handle(submit, root)
    with pytest.raises(ValueError, match="first Gaussian job"):
        tensor.handle({**submit, "confirm": True}, root)
    assert not calls
    result = tensor.handle({**submit, "confirm": True, "confirm_first_run": True}, root)
    assert result["job_id"] == "4242" and len(calls) == 1


def test_after_a_recorded_run_no_extra_confirmation_is_needed(discovered, monkeypatch):
    root, facts, _ = discovered
    store.record_run("riverbend", "gaussian", "gaussian/g16.C02", "2026-12-18")
    result = tensor.handle(request_for(), root)
    assert result["first_run"] is False
    monkeypatch.setattr(
        tensor,
        "_scheduler",
        lambda args, directory: subprocess.CompletedProcess(args, 0, "7\n", ""),
    )
    submitted = tensor.handle(
        {"bundle": "c" * 32, "action": "submit", "confirm": True}, root
    )
    assert submitted["job_id"] == "7"


def test_a_job_no_partition_can_take_leaves_nothing_behind(discovered):
    root, _, _ = discovered
    with pytest.raises(ValueError, match="No partition can run 100 CPUs"):
        tensor.handle(request_for(cpus=100, memory_mib=102400), root)
    assert not (root / ("c" * 32)).exists()


def test_the_partition_follows_the_job_size(discovered):
    root, facts, access = discovered
    # Make the default too short for this job so the choice has to move.
    cpu = next(p for p in facts["partitions"] if p["name"] == "cpu")
    cpu["max_time_minutes"] = 60
    cpu["max_time"] = "01:00:00"
    store.save(facts, access, hostname="login1.riverbend.example.edu")
    with pytest.raises(ValueError, match="cpu: longest job is 01:00:00"):
        tensor.handle(request_for(hours=6), root)
    result = tensor.handle(request_for(hours=1), root)
    assert "#SBATCH --partition=cpu\n" in result["script"]


def test_missing_gaussian_access_is_explained(discovered):
    root, facts, access = discovered
    access = copy.deepcopy(access)
    access["gaussian_license"] = False
    store.save(facts, access, hostname="login1.riverbend.example.edu")
    with pytest.raises(ValueError, match="Unix group g16users"):
        tensor.handle(request_for(), root)


def test_an_explicit_profile_is_never_replaced_by_discovery(discovered, monkeypatch):
    root, _, _ = discovered
    monkeypatch.setenv("INKLY_CLUSTER_PROFILE", str(root / "missing.toml"))
    with pytest.raises(ValueError, match="No cluster profile matches this HPC"):
        tensor.handle(request_for(), root)
    assert not (root / ("c" * 32)).exists()


def test_a_bundled_profile_keeps_its_receipt_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("INKLY_CLUSTER_PROFILE_NAME", "cuttlefish")
    result = tensor.handle(request_for(), tmp_path / "bundles")
    assert "cluster_basis" not in result and "first_run" not in result
    assert "#SBATCH --partition=general\n" in result["script"]
    # A first-run marker on a bundled cluster's receipt is not a requirement.
    submitted = {"bundle": "c" * 32, "action": "submit", "confirm": True}
    monkeypatch.setattr(
        tensor,
        "_scheduler",
        lambda args, directory: subprocess.CompletedProcess(args, 0, "9\n", ""),
    )
    assert tensor.handle(submitted, tmp_path / "bundles")["job_id"] == "9"


def test_the_unprobed_cluster_error_points_to_the_probe(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    monkeypatch.setattr(tensor, "resolve_cluster_profile", lambda: None)
    with pytest.raises(ValueError, match="ink cluster probe"):
        tensor.handle(request_for(), tmp_path / "bundles")


def completed(args, code=0, out="", err=""):
    return subprocess.CompletedProcess(args, code, out, err)


def test_slurm_is_asked_to_check_the_script_and_agrees(discovered, monkeypatch):
    root, _, _ = discovered
    seen = []

    def scheduler(args, directory):
        seen.append(args)
        return completed(args, 0, "", "sbatch: Job 1 to start at 2026-12-19T01:00:00\n")

    monkeypatch.setattr(tensor, "_scheduler", scheduler)
    result = tensor.handle(request_for(), root)
    assert seen == [
        ["sbatch", "--test-only", "--comment=inkly:" + "c" * 32, "job.sbatch"]
    ]
    assert result["slurm_check"]["result"] == "accepted"
    saved = json.loads((root / ("c" * 32) / "receipt.json").read_text())
    assert saved["slurm_check"] == result["slurm_check"]


def test_a_script_slurm_refuses_leaves_nothing_behind(discovered, monkeypatch):
    root, _, _ = discovered
    monkeypatch.setattr(
        tensor,
        "_scheduler",
        lambda args, directory: completed(
            args,
            1,
            "",
            "sbatch: error: Batch job submission failed: Invalid account or "
            "account/partition combination specified\n",
        ),
    )
    with pytest.raises(
        ValueError, match="Slurm would refuse this script: Invalid account"
    ):
        tensor.handle(request_for(), root)
    assert not (root / ("c" * 32)).exists()
    # The same bundle name can be prepared again once the cause is fixed.
    monkeypatch.setattr(
        tensor, "_scheduler", lambda args, directory: completed(args, 0)
    )
    assert tensor.handle(request_for(), root)["slurm_check"]["result"] == "accepted"


def test_an_unreachable_controller_is_recorded_not_fatal(discovered, monkeypatch):
    root, _, _ = discovered
    monkeypatch.setattr(
        tensor,
        "_scheduler",
        lambda args, directory: completed(
            args,
            1,
            "",
            "sbatch: error: Unable to contact slurm controller (connect failure)\n",
        ),
    )
    result = tensor.handle(request_for(), root)
    assert result["slurm_check"]["result"] == "unavailable"
    assert result["first_run"] is True


def test_a_bundled_profile_is_not_checked_with_slurm_at_prepare(tmp_path, monkeypatch):
    monkeypatch.setenv("INKLY_CLUSTER_PROFILE_NAME", "cuttlefish")

    def scheduler(args, directory):
        raise AssertionError(f"unexpected scheduler call: {args}")

    monkeypatch.setattr(tensor, "_scheduler", scheduler)
    result = tensor.handle(request_for(), tmp_path / "bundles")
    assert "slurm_check" not in result


def test_a_returned_result_records_the_run_and_ends_the_first_run(
    discovered, monkeypatch
):
    root, _, _ = discovered
    monkeypatch.setattr(
        tensor, "_scheduler", lambda args, directory: completed(args, 0)
    )
    tensor.handle(request_for(), root)
    monkeypatch.setattr(
        tensor, "_scheduler", lambda args, directory: completed(args, 0, "55\n")
    )
    tensor.handle(
        {
            "bundle": "c" * 32,
            "action": "submit",
            "confirm": True,
            "confirm_first_run": True,
        },
        root,
    )
    log = root / ("c" * 32) / "sample_1.log"
    monkeypatch.setattr(
        tensor,
        "_scheduler",
        lambda args, directory: completed(args, 0, "55|COMPLETED|0:0|\n"),
    )
    fetch = {"bundle": "c" * 32, "action": "fetch"}
    tensor._write(log, b"Normal termination of Gaussian\n")
    with pytest.raises(ValueError, match="incomplete"):
        tensor.handle(fetch, root)
    assert store.load_recipes("riverbend")["programs"] == {}
    log.write_bytes(b"Normal termination of Gaussian\n" * 2)
    tensor.handle(fetch, root)
    entry = store.load_recipes("riverbend")["programs"]["gaussian"]
    assert entry["level"] == "ran" and entry["module"] == "gaussian/g16.C02"
    monkeypatch.setattr(
        tensor, "_scheduler", lambda args, directory: completed(args, 0)
    )
    later = tensor.handle(request_for(bundle="d" * 32), root)
    assert later["first_run"] is False


def test_a_recipes_folder_that_cannot_be_written_does_not_block_the_result(
    discovered, monkeypatch
):
    root, _, _ = discovered
    monkeypatch.setattr(
        tensor, "_scheduler", lambda args, directory: completed(args, 0)
    )
    tensor.handle(request_for(), root)
    monkeypatch.setattr(
        tensor, "_scheduler", lambda args, directory: completed(args, 0, "55\n")
    )
    tensor.handle(
        {
            "bundle": "c" * 32,
            "action": "submit",
            "confirm": True,
            "confirm_first_run": True,
        },
        root,
    )
    tensor._write(
        root / ("c" * 32) / "sample_1.log", b"Normal termination of Gaussian\n" * 2
    )
    monkeypatch.setattr(
        tensor,
        "_scheduler",
        lambda args, directory: completed(args, 0, "55|COMPLETED|0:0|\n"),
    )

    def refuse(*args):
        raise PermissionError("read-only")

    monkeypatch.setattr(store, "record_run", refuse)
    result = tensor.handle({"bundle": "c" * 32, "action": "fetch"}, root)
    assert result["name"] == "sample_1.log"
