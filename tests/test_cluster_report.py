"""The cluster report Desktop shows: the saved check, or a fresh one."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from inkly.discovery import report, store
from inkly.gaussian import tensor
from tests.test_cluster_probe import load_cluster


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC side is Linux-only")
BUNDLE = "e" * 32


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(report, "resolve_cluster_profile", lambda: None)
    return tmp_path


def saved(monkeypatch, name="riverbend"):
    facts, access, _ = load_cluster(name, monkeypatch)
    store.save(facts, access, hostname=f"login1.{name}.example.edu")
    return facts, access


def test_nothing_saved_says_so(home):
    result = report.cluster_report()
    assert result["found"] is False and result["profile"] is None
    assert "has not checked this cluster" in result["summary"]


def test_a_saved_check_is_summarised_with_each_program_trusted_as_far_as_seen(
    home, monkeypatch
):
    saved(monkeypatch)
    result = report.cluster_report()
    assert result["found"] is True and result["cluster"] == "riverbend"
    assert "Cluster: riverbend" in result["summary"]
    assert result["programs"] == [
        {"name": "gaussian", "module": "gaussian/g16.C02", "level": "observed"},
        {"name": "orca", "module": "orca/6.0.1", "level": "observed"},
    ]
    store.record_run("riverbend", "gaussian", "gaussian/g16.C02", "2026-12-18")
    assert report.cluster_report()["programs"][0]["level"] == "ran"
    store.record_run("riverbend", "gaussian", "gaussian/g16.B01", "2026-12-18")
    assert report.cluster_report()["programs"][0]["level"] == "observed"


def test_a_reviewed_profile_is_named_and_trusted(home, monkeypatch):
    saved(monkeypatch)
    monkeypatch.setattr(
        report,
        "resolve_cluster_profile",
        lambda: {
            "name": "Riverbend",
            "software": {"gaussian": {"runtime_verified": True}},
        },
    )
    result = report.cluster_report()
    assert result["profile"] == "Riverbend"
    assert result["programs"][0]["level"] == "reviewed"


def test_a_fresh_check_runs_the_probe_and_saves_it(home, monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    calls = []

    def run_probe():
        calls.append(1)
        return facts, access

    result = report.cluster_report(True, run_probe=run_probe)
    assert calls == [1] and result["found"] is True
    assert store.load(facts["cluster"])[0]["cluster"] == "riverbend"


def test_a_fresh_check_on_a_cluster_that_is_not_slurm_saves_nothing(home):
    facts = {
        "cluster": "other",
        "scheduler": {"supported": False, "detected": ["PBS"]},
    }
    result = report.cluster_report(True, run_probe=lambda: (facts, {}))
    assert result["found"] is False and "PBS" in result["summary"]
    assert not store.cluster_dir().exists()


def test_the_endpoint_offers_and_answers_the_cluster_operation(home, monkeypatch):
    saved(monkeypatch)
    version = tensor.handle({"action": "version", "bundle": BUNDLE})
    assert "cluster" in version["capabilities"]
    result = tensor.handle({"action": "cluster", "bundle": BUNDLE})
    assert result["bundle"] == BUNDLE and result["cluster"] == "riverbend"
    with pytest.raises(ValueError, match="true or false"):
        tensor.handle({"action": "cluster", "bundle": BUNDLE, "probe": "yes"})
