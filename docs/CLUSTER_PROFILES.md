# Cluster profiles

A cluster profile tells Inkly where and how one Slurm cluster runs Gaussian:
the partition, the module, the license group (if the site has one), the
scratch folder and the CPU and memory policy. Inkly needs a profile for the
cluster before it can prepare Gaussian jobs there.

## Where Inkly looks

Inkly picks the first profile that applies:

1. `INKLY_CLUSTER_PROFILE`: the path of a profile file.
2. `INKLY_CLUSTER_PROFILE_NAME`: a profile's file name without `.toml`,
   first among the bundled profiles, then among your own.
3. A bundled profile (`inkly/cluster_profiles/`) whose `host_patterns` match
   the login node's host name. Bundled profiles are reviewed, so they win for
   the clusters they cover. Inkly ships one for Cuttlefish.
4. One of your own profiles in `~/.inkly/cluster_profiles/` whose
   `host_patterns` match. Use this for a cluster that Inkly doesn't ship.

Inkly reads your own profiles only if you own them, they aren't symbolic links,
and neither the files nor the folder can be written by your group or others:

```sh
mkdir -p ~/.inkly/cluster_profiles
chmod 700 ~/.inkly/cluster_profiles
chmod 600 ~/.inkly/cluster_profiles/*.toml
```

5. What `ink cluster probe` learned about this cluster, if you have run it
   (see [CLUSTER_DISCOVERY.md](CLUSTER_DISCOVERY.md)). This is used only when
   no profile applies and neither environment variable above is set. It needs
   a Gaussian 16 module, scratch folder and, if the site has one, membership
   of the Gaussian group; otherwise preparing a job says what is missing.

If nothing applies, preparing a job stops with "No cluster profile matches
this HPC".

### Clusters Inkly has only probed

With a probe result instead of a profile, Inkly chooses the partition for
each job from what the probe found: it skips partitions you may not use,
partitions for GPUs, ones that are down, and ones whose time limit, per-node
limit or nodes are too small for the job. Among those left it prefers the
cluster's default partition, then the one allowing the longest jobs. It names
an account or QOS only when your defaults can't be used on that partition. If
no partition fits, the message lists the reason for each.

Every job prepared this way is also checked with `sbatch --test-only`, which
asks Slurm whether it would accept the script and submits nothing. If Slurm
refuses it, preparing the job stops with Slurm's reason and nothing is kept. If
Slurm can't be reached, the receipt records the check as unavailable and the
job can still be reviewed and confirmed.

Nobody has checked these settings, so the first Gaussian job on such a cluster
is marked as a first run. Review its script, then confirm the first run
explicitly (`confirm_first_run`, in addition to the usual `confirm`) to submit
it. Inkly Desktop asks for this in a second window that lists the partition,
account, QOS and module it chose and whether Slurm accepted the script in a
test. The command line asks you to type `first run`, or takes
`--confirm-first-run` with `submit`. Once a Gaussian job has run correctly with that module (its result was
returned after Slurm reported COMPLETED and every Gaussian stage ended
normally), Inkly records that in the cluster's private recipes file, and later
jobs need only the usual confirmation.

## Writing a profile

```toml
schema_version = 1
name = "Example HPC"
# Matched against the login node's host name (shell-style patterns).
host_patterns = ["login*.example-hpc.edu"]
scheduler = "slurm"
verified_on = "2026-12-18"

[software.gaussian]
installed = true
# Set to true only after a small Gaussian job has completed on this cluster
# with the module, partition and scratch folder below.
runtime_verified = true
runtime_verified_on = "2026-12-18"
advertised_default_module = "gaussian/16-C.02"
# Optional: the Unix group the site requires for Gaussian. Leave it out if
# the site has none; the job then skips the group check.
access_group = "gaussian"
# A per-user folder; {user} becomes your user name when the job runs.
scratch_template = "/scratch/users/{user}"

[software.gaussian.slurm]
verified_partition = "compute"
# The CPU and memory policy Inkly's job script implements. Keep these values.
cpu_hint = "nomultithread"
cpu_selection = "one logical CPU per unique physical core from the allocated cpuset"
cpu_launch = "g16 -c=<selected_cpu_ids>"
# Gaussian's %mem as a share of the Slurm memory, at most 0.75.
auto_memory_fraction = 0.75
memory_rounding = "down"
```

Inkly checks every value before it writes a job script:
- `scheduler` must be `slurm`;
- `runtime_verified` must be true;
- names may use only letters, digits, `.`, `_`, `-` and `/`;
- `scratch_template` must be an absolute path ending in `/{user}`;
- the CPU and memory policy must be the one shown.

A profile that fails a check is refused rather than used.

## Accounts and QOS

A profile describes the cluster, not the person, so it has no Slurm account or
QOS. Jobs use your Slurm defaults.
