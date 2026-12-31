# ORCA jobs

Inkly prepares, submits, watches and returns ORCA calculations the same way as
Gaussian ones. Add `.inp` files in Desktop, or give them to the picker. The HPC
copy of Inkly has to be new enough; Desktop says so if it isn't.

**Status:** tested with a stand-in program, not yet with a real ORCA on a
cluster. The first ORCA job on each cluster needs its own confirmation; read
the script before you confirm it.

## Which ORCA is used

1. **Your own copy**, if you named one. ORCA's license is personal, so some
   sites ask each researcher to register and install it themselves:

   ```sh
   ink cluster orca ~/orca_6_0_1/orca --module openmpi/4.1.6
   ink cluster orca            # which ORCA would be used
   ink cluster orca --forget   # use the cluster's module again; deletes nothing
   ```

   Inkly checks that it is the quantum chemistry program (Linux desktops have an
   unrelated screen reader called `orca`) and that others can't change it.
2. Otherwise **the module `ink cluster probe` found**, with the modules it needs.

You are responsible for having accepted ORCA's license.

## Processes and memory

| In the input | What Slurm is asked for |
|---|---|
| `%pal nprocs N end` or `PALN` (1 if neither) | N tasks on one node |
| `%maxcore M` (4096 if missing), MB for each process | N × M ÷ 0.75 in total |

ORCA can go over `%maxcore` for a while; the extra memory covers that. If you
choose other CPUs or memory in Desktop, Inkly writes matching `%pal` and
`%maxcore` values into the copy that runs. Your own file is not changed.

Inputs with several `$new_job` steps work when every step asks for the same
resources, or when you choose them yourself.

## What an input may contain

Only the input is sent, so it has to be self-contained. Inkly refuses, before
anything is submitted, inputs that read another file (`* xyzfile`, `%moinp`, a
Hessian, point charges, `%compound`) or that set `%base`.

## Results

- **Check & return results** brings back `NAME.out` once ORCA reports that it
  terminated normally and Slurm agrees. ORCA can report success to Slurm after
  an error, so the script checks the output itself.
- `NAME.gbw`, `NAME.xyz`, `NAME.hess` and `NAME_trj.xyz` stay on the HPC in the
  job's folder under `~/.inkly/tensor/`. They are not returned yet.
- A failed job's **Job details** shows ORCA's own error line.
