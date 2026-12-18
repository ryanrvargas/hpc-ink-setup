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
  node types (CPUs, memory, GPUs) and default.
- **You:**
  - whether you may use each partition, and if not, why (for example "none of
    your accounts is allowed");
  - your accounts and default account;
  - your QOS and their limits.
- **Software:** the module system and how many modules it has. For Gaussian
  and ORCA, the default module and any module it needs first. For Gaussian,
  also the license group and whether you're in it, and the scratch folder its
  module sets.
- **Storage:** scratch and work folders you can see, and whether you can
  write to them.
- **What it couldn't check, and why.** Some sites don't let users see
  accounts or partition rules. When that happens, the probe says so instead of
  guessing, and marks a partition "unknown" rather than "yes".

## Where it's saved

Files in `~/.inkly/cluster/`, readable only by you:

- `<cluster>.json`: the cluster facts. These don't name you.
- `<cluster>.user.json`: your accounts, QOS, groups and storage.
- `hosts.json`: which cluster each login host belongs to, for
  `ink cluster show`.

Run the probe again after the cluster changes (a Slurm upgrade, new
partitions, new modules).

## Other schedulers

If Slurm isn't found, the probe says whether the cluster looks like PBS,
Torque or LSF, which Inkly doesn't support yet, and stops.

For administrators, [WHAT-INKLY-RUNS.md](WHAT-INKLY-RUNS.md) lists every
command.
