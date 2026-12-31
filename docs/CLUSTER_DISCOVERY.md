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
  write to them. Some sites keep scratch by project, such as
  `/share/<group>/<you>`; those are found from your Unix groups. If the site
  expects you to make your own folder there, the first job makes it. Folders
  that name a group stay in your private file.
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

## Letting a model fill gaps: `ink cluster interpret`

Optional, and never needed for jobs. The probe finds Gaussian and ORCA by
their module names. On a cluster that names them unusually, or hides the
details, a question stays open: which module provides ORCA, which MPI module
it needs, which Unix group may use Gaussian. If Inkly has a language model set
up, `ink cluster interpret` can ask it.

The model never runs anything. It is given the open questions and a short
summary of the module list (no accounts, groups or job history). It may ask
Inkly for up to ten lookups, each one a fixed read-only command: a module
search by one word, or `module show` for a module the cluster lists. Then it
proposes answers, each with a line it copied from a lookup result.

Inkly checks every proposal itself and drops the ones that fail:

- the question must still be open, so the probe's own findings are never
  overridden;
- a group answer needs a line quoted exactly from a lookup result that names
  the group; a module answer needs the module to have appeared in a lookup
  result (Inkly shows the line that names it, in place of the model's own quote
  when that is not the module's line);
- the module must be on the cluster's list, and a Gaussian or ORCA answer is moved to the
  build the probe would choose: the one the site marks as default, else the highest version; Gaussian's install folder must
  exist and look like a Gaussian one; ORCA must be runnable on the module's
  `PATH`; an MPI answer must be an MPI module; a group must exist here;
- you confirm each answer before it is saved.

Saved answers go in `<cluster>.interpreted.json` (private, mode 0600). They
count as `proposed`, not as proven: Inkly's Cluster window shows them that
way, the first job on the cluster is still a first run that you confirm, and
Slurm still checks every script. They are ignored when the cluster's
fingerprint changes. Run it with `--dry-run` to see what it may run, without a
model.

Whether the layer is worth turning on for a model is measured, not assumed:
`benchmarks/cluster/interpret_acceptance.py` hides answers the probe found and
scores the model on putting them back. It ships only with no wrong answer that
passes the checks, at least one right answer, and under two minutes a run.

## Sharing the module list: `ink cluster sync`

The slowest part of a probe is listing every module, and it is the same for
everyone on the cluster. `ink cluster sync` runs the probe, but first looks in a
shared folder for a module list that another person left for this cluster. If
one matches, the module listing is skipped. If none does, it runs the full
check and then leaves your module list there for the next person. Use
`--no-share` to read only, and `--dry-run` to see what it reads and writes
without running anything.

What is shared is only: the cluster name, its fingerprint, the Slurm version,
the module system and its search path, and the module names with the site's
default marks. No accounts, QOS, groups, partition rules, job history, user
names, home paths or program locations are written. Each person still works out
their own programs, install folders, license groups and access themselves, so
someone else's file can change which module names are listed and nothing more.

The folder is `/scratch/inkly-public/<cluster>/` (set `INKLY_SHARED_CLUSTER_ROOT`
to use another place). It is open to all users with the sticky bit, like
`/tmp`: anyone may add a file, and only a file's owner can replace or delete it.
Each person writes one file, `u-<12 hex characters>.json`, whose name is a hash
of their numeric user ID. Anyone who lists the folder can see each file's owner
and time, so an administrator can tell who has run Inkly there; if that is not
wanted, set the folder to be read-only for most people or remove it.

A file is used only when all of this holds, and anything else means Inkly runs
its own full check:

- it is a regular file of at most 1 MiB, never reached through a link, among the
  newest 20 in the folder;
- it has the same cluster name, fingerprint and file format;
- every module name and path in it is well formed;
- all the files with that fingerprint list the same modules;
- each program module Inkly then looks at (`module show`) exists on this
  cluster; if one does not, the shared list is dropped and the full check runs.

Inkly refuses to write into a folder that is open to everyone but lacks the
sticky bit. The fingerprint changes when the Slurm version, the partitions or the
system module path change, so a stale list is not reused.

## Other schedulers

If Slurm isn't found, the probe says whether the cluster looks like PBS,
Torque or LSF, which Inkly doesn't support yet, and stops.

For administrators, [WHAT-INKLY-RUNS.md](WHAT-INKLY-RUNS.md) lists every
command.
