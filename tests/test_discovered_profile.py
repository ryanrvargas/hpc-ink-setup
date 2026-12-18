"""A Gaussian profile built from a probe result, the recipes store and the
generator changes that go with them."""

from __future__ import annotations

import copy
import os
import stat
import subprocess

import pytest

from inkly.discovery import store
from inkly.discovery.profile import NoDiscoveredProfile, discovered_profile
from inkly.gaussian.job_spec import GaussianJobSpec
from inkly.gaussian.sbatch import gaussian_target, generate_sbatch
from tests.test_cluster_probe import load_cluster


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC side is Linux-only")

SPEC = GaussianJobSpec("water.com", 8, 32768)


def test_a_discovered_profile_feeds_the_generator(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    profile = discovered_profile(facts, access)
    gaussian = profile["software"]["gaussian"]
    assert profile["name"] == "riverbend" and profile["discovered"] is True
    assert gaussian["advertised_default_module"] == "gaussian/g16.C02"
    assert gaussian["access_group"] == "g16users"
    assert gaussian["scratch_template"] == "/scratch/{user}"
    assert gaussian["module_is_cluster_default"] is True
    target = gaussian_target(profile)
    assert target.verified is False
    script = generate_sbatch(SPEC, profile, partition="cpu", account="chem-lab")
    assert "#SBATCH --partition=cpu" in script
    assert "#SBATCH --account=chem-lab" in script
    assert "GAUSSIAN_MODULE=gaussian/g16.C02" in script
    assert "GAUSSIAN_GROUP=g16users" in script
    assert 'SCRATCH_ROOT="/scratch/${REAL_USER}"' in script
    result = subprocess.run(["bash", "-n"], input=script, text=True)
    assert result.returncode == 0


def test_a_site_without_a_license_group_gets_no_group_check(monkeypatch):
    facts, access, _ = load_cluster("coralreef", monkeypatch)
    profile = discovered_profile(facts, access)
    assert "access_group" not in profile["software"]["gaussian"]
    assert "GAUSSIAN_GROUP" not in generate_sbatch(SPEC, profile)


def test_the_first_job_is_flagged_until_a_run_is_recorded(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    module = "gaussian/g16.C02"
    ran = {"programs": {"gaussian": {"module": module, "level": "ran"}}}
    assert gaussian_target(discovered_profile(facts, access, ran)).verified is True
    other = {"programs": {"gaussian": {"module": "gaussian/old", "level": "ran"}}}
    assert gaussian_target(discovered_profile(facts, access, other)).verified is False
    seen = {"programs": {"gaussian": {"module": module, "level": "observed"}}}
    assert gaussian_target(discovered_profile(facts, access, seen)).verified is False


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda f, a: f["scheduler"].update(supported=False), "has not checked"),
        (lambda f, a: f["programs"].pop("gaussian"), "No Gaussian module"),
        (lambda f, a: a.update(gaussian_license=False), "not in it"),
        (lambda f, a: a.update(storage=[]), "scratch folder"),
        (lambda f, a: f.update(partitions=[]), "No Slurm partitions"),
    ],
)
def test_clear_messages_when_discovery_cannot_support_gaussian(
    monkeypatch, mutate, message
):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    facts, access = copy.deepcopy(facts), copy.deepcopy(access)
    facts["programs"]["gaussian"]["scratch"] = None
    mutate(facts, access)
    with pytest.raises(NoDiscoveredProfile, match=message):
        discovered_profile(facts, access)


def test_gaussian_09_is_not_offered(monkeypatch):
    facts, access, _ = load_cluster("oldiron", monkeypatch)
    with pytest.raises(NoDiscoveredProfile, match="not Gaussian 16"):
        discovered_profile(facts, access)


def test_no_saved_check_means_run_the_probe_first():
    with pytest.raises(NoDiscoveredProfile, match="ink cluster probe"):
        discovered_profile(None, None)


def test_recipes_are_private_and_only_name_what_ran(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    assert store.load_recipes("riverbend") == {"programs": {}}
    path = store.record_run("riverbend", "gaussian", "gaussian/g16.C02", "2026-12-18")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    recipes = store.load_recipes("riverbend")
    assert recipes["programs"]["gaussian"] == {
        "module": "gaussian/g16.C02",
        "level": "ran",
        "ran_at": "2026-12-18",
    }
    with pytest.raises(ValueError):
        store.record_run("../evil", "gaussian", "m", "now")


def test_recipes_do_not_look_like_a_saved_cluster(monkeypatch, tmp_path):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    facts = {"cluster": "riverbend"}
    store.save(facts, {}, hostname="login1.riverbend.example.edu")
    store.record_run("riverbend", "gaussian", "gaussian/g16.C02", "2026-12-18")
    assert store.load()[0] == facts
    assert store.load(hostname="unknown.example")[0] == facts  # the only saved one
