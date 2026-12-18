"""Choosing a partition, account and QOS from discovered cluster facts."""

from __future__ import annotations

import copy
import os

import pytest

from inkly.discovery.selection import NoSuitablePartition, choose_settings
from tests.test_cluster_probe import load_cluster


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC side is Linux-only")


def choose(facts, access, cpus=8, memory_mib=32768, hours=24):
    return choose_settings(facts, access, cpus=cpus, memory_mib=memory_mib, hours=hours)


def test_the_default_partition_is_used_when_it_fits(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    chosen = choose(facts, access)
    assert chosen == {"partition": "cpu", "account": None, "qos": None, "usable": "yes"}


def test_a_short_job_still_goes_to_the_default_not_the_debug_partition(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    assert choose(facts, access, hours=1)["partition"] == "cpu"


def test_gpu_partitions_are_never_used_for_a_cpu_job(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    facts["partitions"] = [p for p in facts["partitions"] if p["name"] != "cpu"]
    with pytest.raises(NoSuitablePartition) as error:
        choose(facts, access, hours=48)
    assert "gpu: GPU partition" in str(error.value)


def test_more_cpus_than_any_node_has_names_each_reason(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    with pytest.raises(NoSuitablePartition) as error:
        choose(facts, access, cpus=100)
    message = str(error.value)
    assert "cpu: no node has enough CPUs and memory" in message
    assert "bigmem: none of your groups is allowed" in message
    assert message.startswith("No partition can run 100 CPUs")


def test_a_job_longer_than_every_partition_allows_is_refused(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    with pytest.raises(NoSuitablePartition) as error:
        choose(facts, access, hours=200)
    assert "cpu: longest job is 7-00:00:00" in str(error.value)


def test_memory_beyond_the_largest_node_is_refused(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    with pytest.raises(NoSuitablePartition):
        choose(facts, access, memory_mib=300000)


def test_per_node_limits_are_respected(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    cpu = next(p for p in facts["partitions"] if p["name"] == "cpu")
    cpu["max_cpus_per_node"] = 4
    with pytest.raises(NoSuitablePartition) as error:
        choose(facts, access, hours=48)
    assert "cpu: a job may use at most 4 CPUs per node" in str(error.value)
    cpu["max_cpus_per_node"] = None
    cpu["max_mem_per_node_mib"] = 1000
    with pytest.raises(NoSuitablePartition) as error:
        choose(facts, access, hours=48)
    assert "at most 1000 MiB per node" in str(error.value)


def test_a_partition_you_may_not_use_is_skipped(monkeypatch):
    facts, access, _ = load_cluster("coralreef", monkeypatch)
    # "general" is the default but your account is limited to other partitions.
    assert choose(facts, access, hours=2)["partition"] == "short"
    with pytest.raises(NoSuitablePartition) as error:
        choose(facts, access, hours=5)
    assert "general: your accounts are limited to other partitions" in str(error.value)
    assert "short: longest job is 04:00:00" in str(error.value)


def test_the_qos_walltime_limit_counts(monkeypatch):
    facts, access, _ = load_cluster("coralreef", monkeypatch)
    access = copy.deepcopy(access)
    access["qos_limits"]["normal"]["max_wall_minutes"] = 120
    assert choose(facts, access, hours=2)["partition"] == "short"
    with pytest.raises(NoSuitablePartition) as error:
        choose(facts, access, hours=3)
    assert "your QOS allows at most 120 minutes" in str(error.value)


def test_unreadable_partition_rules_are_used_but_flagged(monkeypatch):
    facts, access, _ = load_cluster("oldiron", monkeypatch)
    chosen = choose(facts, access, cpus=8, memory_mib=16384, hours=24)
    assert chosen["partition"] == "normal"
    assert chosen["usable"] == "unknown"


def test_confirmed_partitions_beat_unconfirmed_ones(monkeypatch):
    facts, access, _ = load_cluster("oldiron", monkeypatch)
    access = copy.deepcopy(access)
    access["partitions"]["long"] = {"usable": "yes", "reason": None}
    assert choose(facts, access, hours=24)["partition"] == "long"


def test_nothing_usable_explains_every_partition(monkeypatch):
    facts, access, _ = load_cluster("sandbar", monkeypatch)
    with pytest.raises(NoSuitablePartition) as error:
        choose(facts, access, cpus=4, memory_mib=8192, hours=2)
    message = str(error.value)
    assert "admin: only root may use it" in message
    assert "main: none of your QOS is allowed" in message
    assert "old: partition is not up" in message


def test_an_account_is_named_only_when_the_default_cannot_be_used(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    facts = copy.deepcopy(facts)
    cpu = next(p for p in facts["partitions"] if p["name"] == "cpu")
    cpu["allow_accounts"] = ["chem-lab", "other"]
    assert choose(facts, access)["account"] is None
    access = copy.deepcopy(access)
    access["accounts"] = ["chem-lab", "other"]
    access["default_account"] = "chem-lab"
    cpu["allow_accounts"] = ["other"]
    assert choose(facts, access)["account"] == "other"


def test_a_qos_is_named_only_when_the_partition_limits_it(monkeypatch):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    facts = copy.deepcopy(facts)
    cpu = next(p for p in facts["partitions"] if p["name"] == "cpu")
    assert choose(facts, access)["qos"] is None
    cpu["allow_qos"] = ["gpu", "normal"]
    assert choose(facts, access)["qos"] == "normal"
    cpu["allow_qos"] = ["gpu"]
    assert choose(facts, access)["qos"] == "gpu"


@pytest.mark.parametrize("hours", [0, -1, 1.5, "2", None, True])
def test_hours_must_be_a_positive_whole_number(monkeypatch, hours):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    with pytest.raises(ValueError, match="positive integer"):
        choose(facts, access, hours=hours)
