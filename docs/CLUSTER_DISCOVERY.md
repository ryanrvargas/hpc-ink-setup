# Cluster discovery: `ink cluster probe`

`ink cluster probe` works out what your cluster offers and what you
personally may use. It only reads: it never submits, changes or deletes
anything.

```sh
ink cluster probe            # check now and save the result
ink cluster probe --dry-run  # list the commands it would run, run nothing
ink cluster show             # show the last saved result
ink cluster probe --json     # the full result as JSON
```

## What it tells you

- **The cluster:** the Slurm version, and every partition with its time limit,
  node types (CPUs, memory, GPUs), default, and any limit on how much of a node
  one job may use (shown as "at most ... per node").
- **You:**
  - whether you may use each partition, and if not, why (for example "none of
    your accounts is allowed");
  - your accounts and default account;
  - your QOS and their limits.
- **Software:** the module system and how many modules it has. For Gaussian
  and ORCA, the default module and any module it needs first. For Gaussian,
  also the license group and whether you're in it, and the scratch folder its
  module sets. Gaussian or ORCA is listed as "not found" when no module exists.
- **Storage:** scratch and work folders you can see, and whether you can
  write to them.
- **What it couldn't check, and why.** Some sites don't let users see
  accounts or partition rules. When that happens, the probe says so instead of
  guessing, and marks a partition "unknown" rather than "yes".

## Where it's saved

Files in `~/.inkly/cluster/`, readable only by you:

- `<cluster>.json`: the cluster facts. These don't name you.
- `<cluster>.user.json`: your accounts, QOS, storage and only the groups that
  matter here (the Gaussian license group and any group a partition is limited
  to). Your other groups are used for the check but not saved.
- `hosts.json`: which cluster each login host belongs to, for
  `ink cluster show`.

Run the probe again after the cluster changes (a Slurm upgrade, new
partitions, new modules).

## Using the result

On a cluster Inkly has no profile for, preparing a Gaussian job uses this
result to pick the partition, account and QOS, and to name the module, license
group and scratch folder. The first job there is a first run that has to be
confirmed separately. See "Clusters Inkly has only probed" in
[CLUSTER_PROFILES.md](CLUSTER_PROFILES.md).

`~/.inkly/cluster/<cluster>.recipes.json` records which program has run
correctly with which module. It is private to you, like the other files.

## Other schedulers

If Slurm isn't found, the probe says whether the cluster looks like PBS,
Torque or LSF, which Inkly doesn't support yet, and stops.

For administrators, [WHAT-INKLY-RUNS.md](WHAT-INKLY-RUNS.md) lists every
command.
