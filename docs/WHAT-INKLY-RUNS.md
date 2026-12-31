# What Inkly runs on your cluster (for HPC administrators)

Inkly runs entirely inside each researcher's own account. It needs no root, no
service and no daemon, and it leaves no process running. Inkly itself writes
in these places only:
- under the person's `~/.inkly`;
- one `PATH` line in `~/.bashrc` at install (this can be turned off);
- any shared folder set in the person's own configuration.

Their jobs write wherever the job scripts say.

Every scheduler command comes from a fixed list in `inkly/slurm_readonly.py`.
Every shell command comes from a fixed list in `inkly/discovery/environment.py`.
Commands run without a shell (except the module scripts below, which need one),
with a time limit and an output cap. Text a person types never becomes part of
a command.

## Cluster discovery: `ink cluster probe`

This runs when a person asks for it, or when Inkly is installed or updated. It
only reads. `ink cluster probe --dry-run` prints the same list without running
anything.

| Purpose | Command |
|---|---|
| Slurm version | `sinfo --version` |
| Cluster settings | `scontrol show config` |
| Partition rules (who may use each) | `scontrol --oneliner show partition` |
| Partition summary (fallback) | `sinfo --format '%P|%a|%D|%c|%m|%G|%l|%L|%s'` |
| Node types per partition | `sinfo --exact --format '%P|%D|%c|%m|%G|%f|%X|%Y|%Z|%d'` |
| The person's accounts and QOS | `sacctmgr --parsable2 show associations where "user=$USER" format=…` |
| The person's default account | `sacctmgr --parsable2 show user "$USER" format=User,DefaultAccount` |
| The person's accounts (fallback) | `sshare --parsable2 --Users --format=Account,User` |
| QOS limits | `sacctmgr --parsable2 show qos format=Name,MaxWall,MaxTRESPU,MaxJobsPU,MaxSubmitPU` |
| Module system | `bash -lc` printing `$LMOD_VERSION`, `$MODULES_VERSION`, `$MODULEPATH` |
| Module list (first one that works) | `$LMOD_DIR/spider -o jsonSoftwarePage $MODULEPATH`, `module -t spider`, `module -t avail` |
| Gaussian and ORCA modules only | `module show <module>`, then reading the install folder's group and permissions |

`scontrol` and `sacctmgr` appear only with `show`; tests refuse any other
subcommand. The cost is a few seconds of login-node time, plus however long
your module tree takes to list. A person normally runs it again only when the
cluster changes.

**What it keeps.** Cluster facts go in `~/.inkly/cluster/<cluster>.json`:
partitions, node types, modules, where Gaussian is installed and its group.
The person's own accounts, QOS and usable partitions go in
`<cluster>.user.json`, with only the groups that matter (the Gaussian license
group and groups a partition is limited to). Both files are private to the person (mode 0600).
Other users' names or jobs are never requested, so they can't appear in
either file.

### Optional: `ink cluster interpret`

Only when a person runs it, and only if a language model is set up. The model
never runs a command. Inkly runs, at the model's request and at most ten per
run, only these read-only lookups:

| Purpose | Command |
|---|---|
| Search the module list by one word (Lmod) | `bash -lc 'module -t spider <word>'` |
| Search the module list by one word (Tcl modules) | `bash -lc 'module -t avail <word>'` |
| Look at one module the cluster lists | `bash -lc 'module show <module>'` |

The word may contain only letters, digits and `. _ + -`, and the module must
already be on the cluster's list. The model is not given accounts, groups or
job history. `ink cluster interpret --dry-run` prints this list.

### Optional: `ink cluster sync` and the shared folder

Only when a person runs it. It runs the same read-only probe commands (the
table above, with the module listing skipped when a matching shared list is
found). It also reads and writes files in one place, `/scratch/inkly-public/<cluster>/`
(or the folder set in `INKLY_SHARED_CLUSTER_ROOT`):

| Action | What |
|---|---|
| Read | the newest 20 regular files named `u-<12 hex>.json`, never through a link, at most 1 MiB each |
| Create, if missing | the folder `/scratch/inkly-public` and `<cluster>/` inside it, mode 1777 (open, sticky, like `/tmp`) |
| Write | one small file per person, `u-<12 hex>.json` (a hash of the numeric user ID), mode 0644, replaced only by its owner |

A file holds the cluster name, fingerprint, Slurm version, module system and
search path, and module names. It holds no accounts, QOS, groups, job history,
user names or home paths. The owner and time of each file are visible to anyone
who lists the folder. `ink cluster sync --dry-run` prints this, and
`--no-share` never writes.

## Answers in `ink` chat

`ink` answers scheduler questions from `squeue`, `sinfo` and `sacct`. It shows
job details only for the person's own jobs, never job names or folders. See
[INK_SLURM.md](INK_SLURM.md) for the list.

## Inkly Desktop's job actions

These run only for the person's own jobs, and only when they click:

| Action | Command | Asks first? |
|---|---|---|
| Check an edited job script, an ORCA script, or any script on a cluster Inkly discovered | `sbatch --test-only` (submits nothing) | no |
| Submit prepared jobs | `sbatch` | yes, with what will be submitted |
| Cancel a waiting job | `scancel --state=PENDING <own job>` | yes |
| Status and results | `squeue` and `sacct` for the person's own jobs | no |

## What Inkly never does

- Runs `srun`, `salloc` or computation on a login node.
- Changes accounts, limits, partitions, nodes or reservations (`sacctmgr` or
  `scontrol` changes), even for a person who is an account coordinator.
- Reads or acts on other users' jobs.
- Uses a language model for discovery or job handling. `ink` chat uses one
  only if the site or the person has configured one.
