# Inkly

Inkly is a Slurm-aware HPC assistant designed to help users work more efficiently on high performance computing systems.

It combines:
- an Ollama-backed language model
- cluster-aware plugin context
- retrieval-based plugin selection
- persistent conversation history
- job-history analytics

The goal is simple: reduce the time users spend searching for documentation, asking repetitive questions, or manually piecing together cluster context before they can get real work done.

Inkly is designed for command-line use in shared research environments and can be configured to use:
- an admin-managed Ollama command
- a direct Ollama server
- an SSH-tunneled Ollama server
- a local `ollama run` workflow

## Windows Desktop: one double-click from this checkout

Double-click [Get-InklyDesktop-Test.cmd](Get-InklyDesktop-Test.cmd). It downloads
[Inkly Desktop 0.7.0 (preview)](https://github.com/thealice-lab/hpc-ink-setup/releases/tag/desktop-v0.7.0)
from this repository's Releases, checks the EXE's exact SHA-256, runs a
local-only smoke test and opens the app. No GitHub sign-in is needed, and the
EXE is **not inside Git**.

This is an **unsigned pre-release**, built by GitHub Actions from `3233588`.
Its EXE SHA-256 is
`E15356129D931A6593D74E6D2227B66B534F96D471E774AAD367C13D6747E39F`.
Windows PowerShell 5.1 and Windows OpenSSH Client are required; Python is
bundled. Actual HPC use also needs the site's network/VPN, verified host key
and an authorized account. From Inkly Desktop 0.6.0, Desktop can install or
update Inkly on your HPC account itself (Connection settings → **Set up Inkly
on the HPC**); earlier builds need a matching Inkly HPC endpoint. See
[Desktop download and testing instructions](docs/DESKTOP.md#download-and-open-inkly-desktop)
for the install location, troubleshooting and standalone helper use.

The packaged Desktop can notify you when a newer release is available, without
downloading or installing it. Turn off **Check for new Desktop releases** in
Connection settings if you prefer not to check.

## What Inkly Does

Inkly helps users interact with an HPC system in a more natural and productive way.

Examples of what it can do:
- prepare, submit, watch and return Gaussian and [ORCA](docs/ORCA.md) jobs from
  Desktop, without needing a language model
- explain Slurm usage and queue behavior
- answer questions about your own jobs and the cluster from live, read-only
  Slurm data ([details](docs/INK_SLURM.md))
- summarize node and partition information
- surface cluster-specific documentation snippets
- provide historical job-intelligence summaries
- use prior conversation context to answer follow-up questions
- route user queries through the most relevant plugins before invoking the model

Inkly is not a scheduler, not an autonomous agent, and not a replacement for cluster policy. It is a retrieval-augmented assistant that helps users work faster and ask better questions.

## Core Features

### 1. Ollama-only backend

Inkly uses Ollama as its model backend.

Supported transport modes:
- `cli_run`
- `direct_host`
- `ssh_tunnel`
- `admin_command`

These modes allow Inkly to work across several deployment patterns, from a local host-side install to a shared admin-managed service.

### 2. Retrieval-based plugin selection

Inkly does not blindly run every plugin for every question.

Instead, it can:
- discover available plugins
- rank them against the user’s query
- execute only the most relevant ones
- assemble their outputs into the final prompt

This helps keep prompts focused and more relevant.

### 3. Persistent conversation history

Inkly stores per-user conversation history and can inject recent context into future prompts.

This improves follow-up questions such as:
- “What about the GPU partition?”
- “Can you explain that again more simply?”
- “Now write the script for that”

Older context can also be summarized when history becomes large.

### 4. Job-history analytics

Inkly can maintain a structured SQLite job-history database and use it for analytics-driven context.

Examples include:
- partition success rates
- memory bucket failure rates
- common failure states
- dataset-size checks before enrichment

This helps Inkly answer questions using actual historical cluster patterns instead of only general advice.

### 5. Interactive terminal response rendering

In interactive terminal use, Inkly can display:
- a loading spinner while waiting for model output
- live character-by-character streaming when output begins

This makes the CLI feel more responsive while still preserving the full response for runtime use.

### 6. Live, read-only Slurm answers

`ink` can answer "why is my job pending?", "how efficient were my jobs?" or
"how many idle nodes are there?" from live `squeue`, `sinfo` and `sacct`
data. It runs only fixed, read-only commands, shows job details only for your
own jobs, never reads job names, and lists the commands it used after the
answer. See [Live Slurm answers in `ink`](docs/INK_SLURM.md).

### 7. Cluster discovery

`ink cluster probe` works out what a Slurm cluster offers and what you may
use there:
- partitions, node types and GPUs;
- your accounts, QOS and limits;
- the module system, and the Gaussian and ORCA modules.

It only reads. It saves the result privately in `~/.inkly/cluster/`, and
reports anything the site doesn't let it see. Where a language model is set
up, `ink cluster interpret` can optionally fill gaps in the module findings;
Inkly checks every answer and you confirm each one. `ink cluster sync` can
reuse the module list another person left in a shared folder, and leave yours
(module names only, no accounts or groups) for the next person. See
[Cluster discovery](docs/CLUSTER_DISCOVERY.md). For administrators,
[What Inkly runs on your cluster](docs/WHAT-INKLY-RUNS.md) lists every
command.

## Architecture Overview

At a high level, Inkly works like this:

1. The user runs `ink <prompt>`
2. Inkly loads validated configuration from `~/.inkly/config.toml`
3. Runtime components are initialized:
   - conversation manager
   - plugin manager
   - retriever
   - Ollama backend
4. Inkly selects and runs relevant plugins
5. Inkly builds a prompt from:
   - response contract
   - conversation history
   - plugin outputs
   - the current user query
6. Inkly sends the prompt to Ollama
7. The final response is streamed or printed back to the user
8. Conversation history is updated

## Repository Layout

A simplified view of the important pieces:

```text
inkly/
  config.py
  ink_core.py
  slurm_readonly.py
  db.py
  jobs.py
  llm/
    backend.py
    ollama_tunnel.py
  core/
    runtime.py
    conversation.py
  plugins/
    manager.py
    queue_status.py
    node_info.py
    my_jobs.py
    my_recent_jobs.py
    jobs_summary.py
    docs_gaussian.py
  retrieval/
    retriever.py
    vector_store.py
    classifier.py
    embedding.py

tests/
scripts/
config.toml
install.py
ink
```

## Requirements

For the Windows TENSOR export → HPC Inkly → TENSOR analysis workflow, follow
[TENSOR files from a Windows laptop](#tensor-files-from-a-windows-laptop) below
and [the complete TENSOR handoff guide](docs/TENSOR.md).

On Windows, [Inkly Desktop](docs/DESKTOP.md) provides file selection, resource
preview, confirmed submission and result monitoring in an application window.
Open `InklyDesktop.exe` or double-click `Inkly Desktop.pyw` when running from source.
Its job summary follows each file's latest status after submission. While it
watches, you can add, preview and submit more inputs on the same connection,
and Stop watching keeps the connection so watching can resume. Windows notifies
you when a watched job returns or ends without a result. **Load my jobs**
fills the list with pending, running and recently finished jobs without
choosing files, and **Job history** lists older jobs with state, date and name
filters; see [Load my jobs and Job history](docs/DESKTOP.md#load-my-jobs-and-job-history). Select
rows to **Cancel job** (pending jobs only, also while Desktop is watching) or **Run again** (cancelled, failed or
edited files, prepared as new jobs and never submitted without confirmation);
see [Cancel a pending job or run a file again](docs/DESKTOP.md#cancel-a-pending-job-or-run-a-file-again).
Before submitting, **CPUs & memory…** sets other CPUs or memory for selected
prepared files; see [Change CPUs and memory](docs/DESKTOP.md#change-cpus-and-memory-before-submitting).
For questions or issues, use the contact line under the window title
(rrv9177@uncw.edu).

For a console workflow, run `tensor.cmd` for a file picker that accepts one or several
TENSOR exports. Connection preferences are saved locally; preview is the default.
See the [file-picker walkthrough](docs/TENSOR_PICKER.md).

The guided helper reuses consistent exported CPU/memory settings, previews the
cluster allocation, asks before submission and returns the verified log through
one OpenSSH connection. TENSOR retains scientific preparation and analysis.
Conversational Gaussian job generation, automatic documentation database
provisioning and independent shared-logging access verification remain separate
work; this file workflow does not imply those tasks are complete.

### For users

- a Linux environment with Python 3
- access to a Slurm-based cluster
- access to an Ollama service through one of the supported modes
- a working Inkly install under `~/.inkly`

### For admins

- an Ollama installation available on a login node or compute node
- one or more models already pulled and ready to serve
- a deployment pattern chosen for users:
  - `admin_command`
  - `direct_host`
  - `ssh_tunnel`

## Installation for Users

> **Cuttlefish users:** Follow [`docs/CUTTLEFISH_SETUP.md`](docs/CUTTLEFISH_SETUP.md) for the current Cuttlefish setup and validation procedure.

This section covers the general user-side installation path.

**Using Inkly Desktop?** From Inkly Desktop 0.6.0, you can skip these steps.
First sign in to your HPC account once the usual way (for example `ssh
<username>@<host>` in a terminal, as your administrator describes), so this
computer trusts the HPC and any first-login steps are done. Then open
Connection settings and choose **Set up Inkly on the HPC**. Desktop signs
in once, fetches its exact release into `~/.inkly/src/hpc-ink-setup` and runs
the same `setup.sh`, so the result is the same as the steps below. See
[Set up Inkly on the HPC](docs/DESKTOP.md#set-up-inkly-on-the-hpc). The
manual steps stay fully supported.

### 1. Clone the repository

```bash
git clone https://github.com/thealice-lab/hpc-ink-setup.git
cd hpc-ink-setup
```

### 2. Run the setup script

```bash
bash setup.sh
```

The setup script will:
- create a private Python environment under `~/.inkly/venv`
- install Inkly Python requirements
- clone and install the Gaussian documentation scraper
- install the Inkly runtime under `~/.inkly/lib`
- initialize `~/.inkly/jobs.db`
- install the `ink` launcher into `~/.inkly/bin/ink`
- configure the installed launcher to use Inkly private Python environment
- optionally add `~/.inkly/bin` to your shell `PATH`
- verify the Gaussian documentation search package is importable

`install.py` is used internally by `setup.sh`; normal users should run `setup.sh`.

### 3. Reload your shell if needed

If path injection is enabled in the install config:

```bash
source ~/.bashrc
```

### 4. Confirm Inkly runs

```bash
ink hello
```

If configuration and backend routing are correct, Inkly should respond in the terminal.

## TENSOR Files from a Windows Laptop

**You need this repository on your laptop as well as a matching Inkly installation
on the HPC.** TENSOR exports a Gaussian input locally. The laptop runs
`scripts/tensor_bridge.py` through the included Windows launcher; that program
uses native OpenSSH to send the input to HPC-side Inkly and bring the finished
log back. You then open the returned file in TENSOR yourself.

The laptop needs Windows PowerShell 5.1, Python 3.9+, Git, Windows OpenSSH Client,
and TENSOR. The HPC needs your own account, Slurm, Gaussian access and the
matching installed Inkly TENSOR endpoint. Connect to your site's network/VPN if
required. The current generator supports the verified Cuttlefish profile;
another cluster needs validated profile/generator support before this workflow
can be used there. Changing the connection hostname alone does not provide that.

### 1. Get the laptop scripts and fill in your connection

Run these commands in **PowerShell on your laptop**, in the folder where you
want to keep the source checkout:

```powershell
git clone https://github.com/thealice-lab/hpc-ink-setup.git
Set-Location hpc-ink-setup
Copy-Item .\scripts\windows\tensor-bridge.example.json .\scripts\windows\tensor-bridge.local.json
notepad .\scripts\windows\tensor-bridge.local.json
```

Edit the local JSON file with your own details:

```json
{
  "host": "YOUR_USERNAME@YOUR_HPC_HOST",
  "ink_path": "~/.inkly/bin/ink",
  "auth": "keyboard-interactive"
}
```

`host` may also be an existing OpenSSH alias. Use `keyboard-interactive` for
password/MFA prompts, or `configured` for existing site-approved SSH key/agent
settings. Never put passwords, private keys or MFA responses in the JSON.
The local settings file and `*.inkly.json` receipts are Git-ignored. Keep
scientific inputs and results outside the source checkout.

The repository includes a generic sign-in dialog and launcher; no personal
`connect_cuttlefish.ps1` file is needed. Check the local prerequisites, then
connect to verify the server fingerprint through your site's procedure:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows\tensor.ps1 -Action check
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows\tensor.ps1 -Action connect
```

In the resulting **HPC shell**, complete [the HPC installation](#installation-for-users)
using the same release/revision as the laptop checkout. Existing HPC installs
must be updated and reinstalled with `bash setup.sh`; cloning newer source alone
does not update the installed launcher. Follow [the endpoint readiness checks](docs/TENSOR.md#2-install-and-verify-the-hpc-side)
before transferring a calculation. Type `exit` to return to the laptop.

### 2. Export, transfer and review

In TENSOR, export a self-contained `.gjf` or `.com` to a research folder on your
laptop. Replace the example path below with that file. Run in **laptop PowerShell**:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows\tensor.ps1 -Action preview -InputFile "C:\Research\sample_1.gjf" -Hours 2
```

This authenticates, uploads the input, generates the HPC script and prints the
resources and recovery receipt; **it does not submit a job**. Choose a suitable
`-Hours` maximum for your calculation. The default is one hour. Consistent CPU
and MB/GB memory settings are reused from the export; see the guide for overrides.

### 3. Submit the reviewed calculation and receive its log

Use the receipt printed by the preview, still in **laptop PowerShell**:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows\tensor.ps1 -Action resume -Receipt "C:\Research\sample_1.gjf.inkly.json"
```

Complete sign-in, review the preview, then enter `y` at
`Submit this calculation? [y/N/s=show SBATCH]` to submit. Leave the laptop awake,
connected to the network/VPN, and the command running while it watches the job.
On successful completion it automatically downloads the checksum-verified log
and prints `Verified output saved: ...`. By default the result is
`C:\Research\returned\sample_1.log`. In TENSOR choose **Analysis & 3D view → Add logs**
and select that file.

If the laptop sleeps or SSH disconnects, run the same `resume` command again.
It monitors the recorded submitted job without submitting another one. Keep the
receipt; do not start another `run` or `preview` to recover a submitted job.
Failed calculations stop for inspection instead of returning a successful result.

After setup, `-Action run -InputFile "C:\Research\new_sample.gjf" -Hours 2`
combines upload, review, confirmation, monitoring and return in one SSH session.
For custom result locations, read-only status, manual fetch and troubleshooting,
see [the complete guide](docs/TENSOR.md).

## Configuration

Inkly loads its runtime settings from:

```text
~/.inkly/config.toml
```

The main config sections are:
- `[install]`
- `[state]`
- `[logging]`
- `[logging.shared]`
- `[logging.history]`
- `[intelligence]`
- `[conversation]`
- `[core]`
- `[retrieval]`
- `[llm]`
- `[ollama]`

### Example `llm` section

```toml
[llm]
model = "llama3-cuttlefish:latest"
```

### Example `ollama` section

```toml
[ollama]
mode = "admin_command"
command_path = "/opt/ollama/ollama"
command_args = []
tunnel_enabled = false
ssh_target = ""
remote_host = "127.0.0.1"
remote_port = 11434
local_host = "127.0.0.1"
local_port = 11434
startup_timeout_sec = 30
manage_server = false
use_direct_host = false
direct_host = ""
direct_port = 11434
```

## Ollama Deployment Modes

Inkly supports multiple ways to reach an Ollama model.

### 1. `admin_command`

Use this when an admin provides a managed Ollama command on the login node or another shared environment.

Inkly sends prompts through stdin to the configured command path. This avoids command-line length issues and works well for shared, centrally managed deployments.

Use this when:
- admins want users to call a controlled command
- the model runtime should be wrapped in a specific environment
- users should not manage the Ollama process themselves

### 2. `direct_host`

Use this when an Ollama server is already running on a reachable host and port.

Inkly sets `OLLAMA_HOST` and calls `ollama run <model>` against that server.

Use this when:
- the server is already up
- users can connect directly to it
- admins want a shared model endpoint without wrapping the command locally

### 3. `ssh_tunnel`

Use this when the Ollama server is running remotely and should be reached through a local SSH tunnel.

Use this when:
- direct network access is restricted
- users are allowed to tunnel to the model host
- the model runs on another node, such as a GPU node

### 4. `cli_run`

Use this when `ollama run <model>` should execute locally against a local Ollama environment.

This is the simplest mode and is most useful for local development, testing, or single-user setups.

## Admin Setup Guide

This section is for cluster administrators or maintainers who want to provide Inkly-backed model access to users.

### Goal

Make an Ollama model available in a way that cluster users can reach through one of Inkly’s supported transport modes.

### Deployment Pattern A: `admin_command`

This is often the cleanest shared deployment pattern for login-node usage.

#### What admins do

1. Install Ollama in a shared location
2. Pull the models that should be available
3. Provide a wrapper or managed executable path
4. Configure environment variables so service behavior is predictable
5. Point users to the correct `command_path`

#### Example wrapper

```bash
#!/bin/bash

export OLLAMA_KEEP_ALIVE=-1
export OLLAMA_MAX_LOADED_MODELS=1
export OLLAMA_NUM_PARALLEL=1
export OLLAMA_MAX_QUEUE=1
export CUDA_VISIBLE_DEVICES=""
export OLLAMA_NO_CLOUD=1

exec /opt/ollama/bin/ollama
```

#### What this wrapper does

This wrapper does not start a persistent server by itself. It prepares the runtime environment before the Ollama executable is invoked.

These variables are useful because they shape service behavior:

- `OLLAMA_KEEP_ALIVE=-1` keeps the model loaded instead of unloading it after each request
- `OLLAMA_MAX_LOADED_MODELS=1` limits simultaneous loaded models
- `OLLAMA_NUM_PARALLEL=1` limits parallel generation work
- `OLLAMA_MAX_QUEUE=1` constrains request queueing
- `CUDA_VISIBLE_DEVICES=""` hides GPUs in a CPU-only login-node scenario
- `OLLAMA_NO_CLOUD=1` disables cloud behavior

In practice, admins may use a wrapper like this as part of a larger service setup or managed command path policy.

#### User config for this mode

```toml
[ollama]
mode = "admin_command"
command_path = "/opt/ollama/ollama"
command_args = []
```

If admins expose a different wrapper path, users should point `command_path` to that instead.

### Deployment Pattern B: shared Ollama server on another node

This pattern is useful when the model should run on a GPU node or another dedicated host.

#### What admins do

1. Install Ollama on the serving node
2. Pull the desired model
3. Start the Ollama server
4. Keep the service alive
5. Expose it to users either directly or through SSH tunneling

#### Example server startup idea

The exact startup method depends on local policy, but conceptually the admin needs a persistent Ollama service bound to the desired host and port, usually `11434`.

Users then choose either:
- `direct_host`
- `ssh_tunnel`

#### User config for direct host

```toml
[ollama]
mode = "direct_host"
direct_host = "gpu-node-or-hostname"
direct_port = 11434
```

#### User config for SSH tunnel

```toml
[ollama]
mode = "ssh_tunnel"
ssh_target = "user@gpu-node-or-hostname"
remote_host = "127.0.0.1"
remote_port = 11434
local_host = "127.0.0.1"
local_port = 11434
```

## Conversation History

Inkly stores persistent per-user conversation history under:

```text
~/.inkly/conversations/
```

This allows follow-up questions to make sense without forcing the user to restate earlier context.

Set `[state].conversation_dir` to use another private, per-account location.
History directories use mode `0700` and files use `0600` on Linux. Existing history
is preserved in the default directory as a private recovery copy; configured
storage outages fall back to that copy and synchronize on the next successful write.
Conversation text is never included in diagnostic events.

Private diagnostic JSONL events use `[state].log_dir` (default `~/.inkly/logs`).
New Cuttlefish installs enable shared collection at `/scratch/inklys-logs/shared` for
`hpc_pulatovd_lab` members only. The installer can create the root and purpose README, and explains access
and opt-out settings. It separates metadata diagnostics, group-readable filtered
chat snapshots and owner-private full archives. Never enter credentials: filtering
cannot catch every secret. Administrators manage scratch cleanup. See
[the shared logging guide](docs/SHARED_OBSERVABILITY.md)
for configuration, privacy rules, migration behavior, and the two-account verification checklist.

An explicitly provisioned NFSv4 collector layout also lets the directory owner
review shared logs without joining the lab group. Only that owner and approved
lab accounts can contribute; private histories retain owner-only access.

Conversation behavior is configured under:

```toml
[conversation]
enabled = true
max_messages = 20
summarize = true
summary_trigger = 30
max_summary_chars = 1200
```

### What these fields mean

- `enabled`: turn conversation persistence on or off
- `max_messages`: how many recent turns to keep directly in prompt context
- `summarize`: whether older context should be compressed
- `summary_trigger`: history length at which summarization begins
- `max_summary_chars`: how large the summary block can become

## Retrieval and Plugin Selection

Inkly can use retrieval to decide which plugins are relevant to a query.

Configured under:

```toml
[retrieval]
enabled = true
top_k = 3
fallback_to_all_plugins = true
min_score = 0.0
index_path = "~/.inkly/retrieval_index.json"
```

### What this means

- `enabled`: whether retrieval-based plugin selection is active
- `top_k`: maximum number of high-ranking plugins to use
- `fallback_to_all_plugins`: whether to fall back if retrieval yields nothing
- `min_score`: minimum score threshold
- `index_path`: where the retrieval index is stored

### Why this matters

Without retrieval, Inkly may run too much context for simple questions.

With retrieval, Inkly can narrow the context to the plugin outputs most likely to matter.

## Built-in Plugin Types

The current design supports plugin discovery and execution through the plugin manager.

Typical plugin categories include:
- queue status
- node and partition information
- job-history summaries
- static cluster documentation snippets

## Building Custom Plugins

Inkly’s plugin system is designed to be simple to extend.

A plugin should:
- live under `inkly/plugins/`
- define `PLUGIN_META`
- provide a `run()` function that returns formatted text

At a high level, `PLUGIN_META` should describe:
- `name`
- `description`
- `category`
- `example_queries`

### Good plugin design principles

- keep output concise
- return clean, formatted text
- avoid side effects
- avoid assuming interactive shell state
- make plugin output useful as prompt context

### Example plugin ideas

- partition availability summaries
- license usage summaries
- cluster-specific software usage notes
- common job failure explanations
- scheduler policy reminders

## Job-History Database and Analytics

Inkly can maintain a structured job-history database in:

```text
~/.inkly/jobs.db
```

This supports analytics-backed context rather than relying only on generic model answers.

### Why this matters

Historical job outcomes can help answer questions like:
- which partitions succeed most often
- whether large-memory jobs fail more frequently
- what failure states are most common
- whether there is enough data to trust enrichment

### Common analytics concepts

- **dataset size**: how many jobs are present in the database
- **partition success rate**: fraction of jobs that completed successfully by partition
- **memory bucket failure rate**: failure rate grouped by requested memory ranges
- **failure distribution**: most common failure states such as `FAILED`, `TIMEOUT`, or `CANCELLED`

These summaries are intended to give users a more grounded picture of cluster behavior.

## Example Usage

### Basic query

```bash
ink hello
```

### Ask about partitions

```bash
ink what partitions are available and which ones have GPUs
```

### Ask about queue state

```bash
ink how busy is the cluster right now
```

### Ask about job behavior

```bash
ink do high-memory jobs fail more often on this cluster
```

### Ask for documentation help

```bash
ink how do I run Gaussian on this cluster
```

## Current Limitations

- Inkly is only as useful as the model, plugins, and cluster context available to it
- model quality depends on the Ollama model selected by the deployment
- plugin coverage determines how cluster-aware the final answers can be
- prompt assembly and truncation behavior may continue to evolve
- shared-service deployment still requires admin setup and operational discipline
- container support is not part of the current documented workflow

## Roadmap Direction

Inkly is moving toward:
- stronger retrieval-augmented HPC assistance
- richer cluster-aware plugins
- improved prompt assembly
- clearer deployment patterns for shared Ollama services

## Contributing

If you want to contribute:
- keep changes aligned with the Ollama-only architecture
- prefer clean, testable Python modules
- avoid reintroducing stale Copilot or Node/NVM assumptions
- update tests and documentation when behavior changes

## Summary

Inkly is a Slurm-aware command-line HPC assistant built around Ollama, retrieval-selected plugin context, conversation history, and job-history analytics.

Its purpose is to help users work faster, reduce friction, and spend less time hunting for answers that the system can surface directly from the command line.
