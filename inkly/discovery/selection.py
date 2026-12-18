"""Choose a partition, account and QOS for one job from what discovery found.

``choose_settings`` looks at the saved cluster facts and the person's own
access and picks where a Gaussian job should go. It is deterministic and only
reads those two records. When nothing fits it says why for each partition, so
the person can fix the request instead of guessing.
"""

from __future__ import annotations


class NoSuitablePartition(ValueError):
    """No partition can take the job; the message lists why for each one."""


def _cores(node_type: dict):
    """Physical cores on one node of this type, or None when unknown."""
    sockets = node_type.get("sockets")
    per_socket = node_type.get("cores_per_socket")
    if sockets and per_socket:
        return sockets * per_socket
    cpus, threads = node_type.get("cpus"), node_type.get("threads_per_core")
    if cpus and threads:
        return cpus // threads
    return cpus


def _node_fit(partition: dict, cpus: int, memory_mib: int):
    """None if some node type can run the job, otherwise the reason it can't."""
    cap_cpus = partition.get("max_cpus_per_node")
    cap_memory = partition.get("max_mem_per_node_mib")
    if cap_cpus and cpus > cap_cpus:
        return f"a job may use at most {cap_cpus} CPUs per node"
    if cap_memory and memory_mib > cap_memory:
        return f"a job may use at most {cap_memory} MiB per node"
    types = partition.get("node_types") or []
    if not types:
        return None
    for node_type in types:
        cores = _cores(node_type)
        memory = node_type.get("memory_mib")
        if (cores is None or cpus <= cores) and (
            memory is None or memory_mib <= memory
        ):
            return None
    return "no node has enough CPUs and memory"


def _qos_for(partition: dict, access: dict):
    """The QOS to name for this partition, or None to use the person's default."""
    allowed = partition.get("allow_qos") or []
    mine = access.get("qos") or []
    if not allowed or any(name.upper() == "ALL" for name in allowed):
        return None
    usable = [name for name in mine if name in allowed]
    if not usable:
        return None
    return "normal" if "normal" in usable else usable[0]


def _account_for(partition: dict, access: dict):
    """An account to name, only when the default one can't use this partition."""
    allowed = partition.get("allow_accounts") or []
    denied = set(partition.get("deny_accounts") or [])
    mine = access.get("accounts") or []
    default = access.get("default_account")
    if not allowed or any(name.upper() == "ALL" for name in allowed):
        return None
    if default and default in allowed and default not in denied:
        return None
    for name in mine:
        if name in allowed and name not in denied:
            return name
    return None


def _wall_limit(qos_name, access: dict, partition: dict):
    """Longest walltime in minutes the chosen QOS permits, or None."""
    limits = access.get("qos_limits") or {}
    name = qos_name
    if name is None:
        for row in access.get("associations") or []:
            if row.get("default_qos"):
                name = row["default_qos"]
                break
    if name is None and len(access.get("qos") or []) == 1:
        name = access["qos"][0]
    return (limits.get(name) or {}).get("max_wall_minutes")


def choose_settings(
    facts: dict, access: dict, *, cpus: int, memory_mib: int, hours: int
) -> dict:
    """Pick the partition, account and QOS for a job of this size.

    Returns ``{"partition", "account", "qos", "usable"}``. ``account`` and
    ``qos`` are None unless the person's defaults can't be used on that
    partition. ``usable`` is "yes" when discovery confirmed the partition, or
    "unknown" when the partition rules couldn't be read (Slurm's own check
    decides then). Raises ``NoSuitablePartition`` with a reason per partition.
    """
    if type(hours) is not int or hours < 1:
        raise ValueError("hours must be a positive integer")
    minutes = hours * 60
    rejected, fits = [], []
    verdicts = access.get("partitions") or {}
    for partition in facts.get("partitions") or []:
        name = partition["name"]
        verdict = verdicts.get(name, {})
        usable = verdict.get("usable", "unknown")
        if usable == "no":
            rejected.append(f"{name}: {verdict.get('reason') or 'not allowed for you'}")
            continue
        if partition.get("state") not in (None, "UP"):
            rejected.append(f"{name}: partition is not up")
            continue
        if partition.get("gpus_per_node"):
            rejected.append(f"{name}: GPU partition (Gaussian runs on CPUs here)")
            continue
        limit = partition.get("max_time_minutes")
        if limit is not None and minutes > limit:
            rejected.append(f"{name}: longest job is {partition.get('max_time')}")
            continue
        reason = _node_fit(partition, cpus, memory_mib)
        if reason:
            rejected.append(f"{name}: {reason}")
            continue
        qos = _qos_for(partition, access)
        wall = _wall_limit(qos, access, partition)
        if wall is not None and minutes > wall:
            rejected.append(f"{name}: your QOS allows at most {wall} minutes")
            continue
        fits.append((partition, usable, qos))

    if not fits:
        detail = "; ".join(rejected) or "no partitions were found"
        raise NoSuitablePartition(
            f"No partition can run {cpus} CPUs, {memory_mib} MiB for {hours} h. "
            f"{detail}."
        )

    # Confirmed partitions beat unconfirmed ones; then the cluster's default;
    # then the one that allows the longest jobs, and the most nodes.
    fits.sort(
        key=lambda item: (
            item[1] != "yes",
            not item[0].get("default"),
            -(item[0].get("max_time_minutes") or 10**9),
            -(item[0].get("total_nodes") or 0),
            item[0]["name"],
        )
    )
    partition, usable, qos = fits[0]
    return {
        "partition": partition["name"],
        "account": _account_for(partition, access),
        "qos": qos,
        "usable": usable,
    }
