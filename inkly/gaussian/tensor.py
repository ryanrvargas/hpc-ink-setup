"""One private Gaussian bundle per TENSOR handoff; JSON over authenticated SSH."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from inkly.cluster_profile import resolve_cluster_profile
from inkly.discovery import store as discovery_store
from inkly.discovery.profile import NoDiscoveredProfile, discovered_profile
from inkly.discovery.selection import choose_settings
from inkly.core.storage import history_lock, private_directory, private_open
from inkly.gaussian.job_spec import GaussianJobSpec
from inkly.gaussian.job_insights import job_details
from inkly.gaussian.job_list import list_jobs, statuses
from inkly.gaussian import script_revision
from inkly.gaussian import submission
from inkly.gaussian.sbatch import generate_sbatch
from inkly.orca import job as orca_job


MAX_INPUT = 5 * 1024 * 1024
MAX_OUTPUT = 64 * 1024 * 1024
# Desktop asks for these before using newer operations; older endpoints reply
# "Unsupported operation" to "version" and keep the session open.
CAPABILITIES = (
    "prepare",
    "submit",
    "status",
    "fetch",
    "cancel",
    "version",
    "job_details",
    "jobs",
    "input",
    "revise_script",
    "check_submission",
    "cluster",
    "statuses",
)
# Programs whose inputs "prepare" accepts beyond Gaussian, reported beside the
# operations so Desktop can tell an older HPC copy apart.
PROGRAMS = ("orca",)
# Slurm accounting can lag scancel by a moment; re-read briefly, never retry it.
CANCEL_STATUS_READS = 5


def _read(path, limit=MAX_OUTPUT):
    with os.fdopen(private_open(path, os.O_RDONLY), "rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("File exceeds the transfer limit")
    return data


def _write(path, data):
    with os.fdopen(
        private_open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb"
    ) as out:
        out.write(data)


def _save(path, record):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".receipt-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(record, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(name).unlink(missing_ok=True)


def _validate_input(data):
    """Accept self-contained TENSOR Link1 inputs, without external file paths."""
    text = data.decode("utf-8")
    if "\x00" in text:
        raise ValueError("Gaussian input must be a text file without NUL bytes")
    sections = re.split(r"(?im)^\s*--link1--\s*$", text)
    for section in sections:
        header = True
        has_route = False
        for line in section.splitlines():
            if line.lstrip().startswith("@"):
                raise ValueError("External Gaussian include files are unsupported")
            if header and line.lstrip().startswith("#"):
                has_route, header = True, False
            if header and line.lstrip().startswith("%"):
                match = re.fullmatch(r"\s*%(\w+)\s*=\s*(\S+)\s*", line)
                if not match:
                    raise ValueError("Unsupported Gaussian Link0 directive")
                key, value = match.groups()
                if key.lower() in {"chk", "rwf"}:
                    if not re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9_.-]*\." + key.lower(), value, re.I
                    ):
                        raise ValueError("Checkpoint/RWF must be local filenames")
                elif key.lower() not in {"mem", "nproc", "nprocshared"}:
                    raise ValueError("Unsupported Gaussian Link0 directive")
        if not has_route:
            raise ValueError("Every Gaussian Link1 section needs a route")
    return len(sections)


def _scheduler(args, directory):
    return subprocess.run(
        args, cwd=directory, capture_output=True, text=True, timeout=30, check=False
    )


def _profile_chosen_explicitly() -> bool:
    """A profile named in the environment is never replaced by discovery."""
    return any(
        os.environ.get(name, "").strip()
        for name in ("INKLY_CLUSTER_PROFILE", "INKLY_CLUSTER_PROFILE_NAME")
    )


def _resource_preview(data, request, profile):
    """Reuse only explicit, consistent Link0 settings from every exported stage."""
    exported_cpus, exported_memory = [], []
    for section in re.split(r"(?im)^\s*--link1--\s*$", data.decode("utf-8")):
        cpus, memory = [], []
        for line in section.splitlines():
            if line.lstrip().startswith("#"):
                break
            match = re.fullmatch(
                r"\s*%(nprocshared|nproc|mem)\s*=\s*(\S+)\s*", line, re.I
            )
            if not match:
                continue
            key, value = match.groups()
            if key.lower() != "mem":
                cpus.append(int(value) if re.fullmatch(r"[1-9][0-9]*", value) else None)
            else:
                amount = re.fullmatch(r"([1-9][0-9]*)(MB|GB)", value, re.I)
                memory.append(
                    int(amount[1]) * (1024 if amount[2].upper() == "GB" else 1)
                    if amount
                    else None
                )
        exported_cpus.append(cpus[0] if cpus and len(set(cpus)) == 1 else None)
        exported_memory.append(memory[0] if memory and len(set(memory)) == 1 else None)

    cpus = request.get("cpus")
    if cpus is None:
        if None in exported_cpus or len(set(exported_cpus)) != 1:
            raise ValueError(
                "TENSOR CPU settings are missing or differ; specify --cpus"
            )
        cpus = exported_cpus[0]
    try:
        fraction = Decimal(
            str(profile["software"]["gaussian"]["slurm"]["auto_memory_fraction"])
        )
    except (KeyError, TypeError, InvalidOperation):
        raise ValueError("Invalid trusted Gaussian memory fraction") from None
    if not fraction.is_finite() or not 0 < fraction <= Decimal("0.75"):
        raise ValueError("Invalid trusted Gaussian memory fraction")
    memory_mib = request.get("memory_mib")
    if memory_mib is None:
        if None in exported_memory or len(set(exported_memory)) != 1:
            raise ValueError(
                "TENSOR memory is missing, unsupported or differs; specify --memory-mib"
            )
        # Invert the same conservative policy used by the deterministic generator.
        memory_mib = int(
            (Decimal(exported_memory[0]) / fraction).to_integral_value(
                rounding=ROUND_CEILING
            )
        )
    spec = GaussianJobSpec(request["name"], cpus, memory_mib)
    return spec, {
        "cpus": spec.cpus,
        "cpus_source": "explicit override"
        if request.get("cpus") is not None
        else "TENSOR export",
        "slurm_memory_mib": spec.slurm_memory_mib,
        "gaussian_memory_mb": int(
            (Decimal(spec.slurm_memory_mib) * fraction).to_integral_value(
                rounding=ROUND_FLOOR
            )
        ),
        "memory_source": "explicit Slurm override"
        if request.get("memory_mib") is not None
        else "TENSOR export plus cluster headroom",
        "exported_cpus": exported_cpus,
        "exported_memory_mb": exported_memory,
        "hours": request.get("hours", 1),
    }


def program_name(receipt):
    return "ORCA" if receipt.get("program") == "orca" else "Gaussian"


def _state(directory, receipt):
    job = receipt.get("job_id")
    if not job:
        return {"state": receipt["submission"], "exit_code": None}
    result = _scheduler(
        ["sacct", "-j", job, "-X", "-n", "-P", "-o", "JobIDRaw,State,ExitCode"],
        directory,
    )
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            fields = line.strip().split("|")
            if len(fields) >= 3 and fields[0] == job:
                return {"state": fields[1], "exit_code": fields[2]}
    result = _scheduler(
        ["squeue", "--noheader", "--jobs", job, "--format", "%A|%T"], directory
    )
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            fields = line.strip().split("|")
            if len(fields) == 2 and fields[0] == job:
                return {"state": fields[1], "exit_code": None}
    return {"state": "UNKNOWN", "exit_code": None}


def _base_state(status):
    """Group scheduler detail such as "CANCELLED by 1234" under its state."""
    words = str(status.get("state") or "").split()
    return words[0].upper() if words else "UNKNOWN"


def _cancel(directory, receipt, request):
    """Cancel only a still-PENDING job recorded for this bundle; never resubmit."""
    if request.get("confirm") is not True:
        raise ValueError("Cancellation requires explicit confirmation")
    job = receipt.get("job_id")
    if not job:
        raise ValueError("No Slurm job is recorded for this input; nothing to cancel")
    current = _base_state(_state(directory, receipt))
    if current != "PENDING":
        raise ValueError(
            f"Only PENDING jobs can be cancelled; Slurm reports {current} for job {job}"
        )
    # Record the request before Slurm acts, as submission does. A lost reply
    # then still shows that a cancellation was asked for.
    receipt.setdefault("cancel_requested", []).append(
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    _save(directory / "receipt.json", receipt)
    # --state=PENDING: a job that started in the meantime is left running.
    result = _scheduler(["scancel", "--state=PENDING", job], directory)
    if result.returncode != 0:
        raise ValueError(
            f"Cancellation of job {job} is unconfirmed; check its status before trying again"
        )
    status = _state(directory, receipt)
    for _ in range(CANCEL_STATUS_READS - 1):
        if _base_state(status) != "PENDING":
            break
        time.sleep(1)
        status = _state(directory, receipt)
    return {**receipt, **status}


def _revise(directory, receipt, request):
    """Store the researcher's own script for a job that was never submitted.

    Nothing is locked: the researcher may change or replace any line. Only a
    script Slurm cannot accept is refused; anything else comes back as
    warnings. The first generated script is kept so it can be restored.
    """
    if receipt["submission"] != "PREPARED":
        raise ValueError(
            "Only a prepared job that has not been submitted can have its script changed"
        )
    current = _read(directory / "job.sbatch", script_revision.MAX_SCRIPT * 4)
    if (
        request.get("expected_sha256") != receipt["script_sha256"]
        or hashlib.sha256(current).hexdigest() != receipt["script_sha256"]
    ):
        raise ValueError(
            "The script changed since it was opened; open View script again"
        )
    text = script_revision.normalize(request.get("script"))
    original = directory / "job.sbatch.generated"
    if not receipt.get("script_edited"):
        # job.sbatch is still the generated script; keep that copy once.
        if not original.exists():
            _write(original, current)
        receipt["generated_script_sha256"] = receipt["script_sha256"]
    generated = _read(original, script_revision.MAX_SCRIPT * 4)
    if hashlib.sha256(generated).hexdigest() != receipt["generated_script_sha256"]:
        raise ValueError("The saved generated script changed; prepare again")
    data = text.encode()
    temporary = directory / f".revise-{os.urandom(8).hex()}.sbatch"
    try:
        _write(temporary, data)
        if data == generated:
            # Back to what Inkly generated: nothing for Slurm to check.
            warnings = []
            for key in ("script_edited_at", "script_resources"):
                receipt.pop(key, None)
            receipt["script_edited"] = False
        else:
            resources, warnings = script_revision.check(
                text,
                generated.decode("utf-8"),
                _scheduler,
                directory,
                temporary.name,
                f"inkly:{receipt['bundle']}",
                resolve_cluster_profile(),
            )
            receipt.update(
                script_edited=True,
                script_edited_at=datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                script_resources=resources,
            )
        os.replace(temporary, directory / "job.sbatch")
    finally:
        temporary.unlink(missing_ok=True)
    receipt["script_sha256"] = hashlib.sha256(data).hexdigest()
    _save(directory / "receipt.json", receipt)
    return {
        **receipt,
        **_state(directory, receipt),
        "script": text,
        "generated_script": generated.decode("utf-8"),
        "warnings": warnings,
    }


def _remember_run(receipt):
    """Note that a program ran correctly on a probed cluster with this module.

    Only jobs prepared from a probe result are recorded. The record is a
    convenience, so a folder that cannot be written never blocks a result.
    """
    basis = receipt.get("cluster_basis")
    if not basis or basis.get("source") != "discovered":
        return
    try:
        discovery_store.record_run(
            basis["cluster"],
            receipt.get("program", "gaussian"),
            basis["module"],
            _now(),
        )
    except (OSError, ValueError, KeyError):
        pass


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refused(directory, receipt, result):
    """Reopen a submission Slurm clearly refused; otherwise leave it unknown.

    Slurm creates no job when it answers with a validation error. The queue
    is still checked for the bundle's comment first; any doubt keeps
    SUBMISSION_UNKNOWN, which is never submitted again automatically.
    """
    reason = submission.refusal(result)
    if not reason:
        return
    try:
        queue = _scheduler(
            ["squeue", "--noheader", "--user", str(os.getuid()), "--format", "%A|%k"],
            directory,
        )
    except (OSError, subprocess.SubprocessError):
        return
    comment = f"inkly:{receipt['bundle']}"
    listed = [line.strip().partition("|")[2] for line in queue.stdout.splitlines()]
    if queue.returncode != 0 or comment in {note.strip() for note in listed}:
        return
    receipt.update(
        submission="PREPARED", submit_refused={"at": _now(), "reason": reason}
    )
    _save(directory / "receipt.json", receipt)
    raise ValueError(
        f"{submission.REFUSED}: {reason}. It is still prepared; change it and "
        "submit again."
    )


def _check_submission(directory, receipt, request):
    """Settle SUBMISSION_UNKNOWN from evidence; reopen only when asked.

    A job found in the queue, in accounting or by its Slurm log is recorded
    as submitted. With nothing found, the receipt goes back to PREPARED only
    when the request says reopen, every place could be checked, and the
    attempt is old enough for accounting to have caught up.
    """
    if receipt["submission"] != "SUBMISSION_UNKNOWN":
        raise ValueError("Only an unconfirmed submission can be checked")
    attempted = submission.attempted_at(directory, receipt)
    job, answered = submission.find_job(_scheduler, directory, receipt, attempted)
    if job:
        receipt.update(job_id=job, submission="SUBMITTED", submission_found_at=_now())
        _save(directory / "receipt.json", receipt)
        return {**receipt, **_state(directory, receipt), "found": True}
    if request.get("reopen") is not True:
        return {**receipt, **_state(directory, receipt), "found": False}
    if not answered:
        raise ValueError(
            "Slurm's queue or accounting could not be checked; nothing was changed"
        )
    if datetime.now(timezone.utc) - attempted < submission.SETTLE:
        raise ValueError(
            "The submission was attempted less than 2 minutes ago; check again "
            "in a few minutes"
        )
    receipt.update(submission="PREPARED", submission_reopened_at=_now())
    _save(directory / "receipt.json", receipt)
    return {**receipt, **_state(directory, receipt), "found": False}


def _prepare_orca(directory, request, data):
    """Prepare one ORCA input; Slurm checks the script and nothing is submitted."""
    name, bundle = request["name"], request["bundle"]
    if not orca_job.INPUT_NAME.fullmatch(name):
        raise ValueError("The input must be a safe .inp filename")
    facts, access = discovery_store.load()
    made = orca_job.build(
        request,
        data,
        resolve_cluster_profile(),
        facts,
        access,
        discovery_store.load_recipes,
    )
    script = made["script"].encode()
    directory.mkdir(mode=0o700)
    private_directory(directory)
    _write(directory / name, data)
    _write(directory / orca_job.RUN_NAME, made["run_input"])
    _write(directory / "job.sbatch", script)
    try:
        accepted = script_revision.test_only(
            _scheduler, directory, "job.sbatch", f"inkly:{bundle}"
        )
    except ValueError:
        shutil.rmtree(directory)
        raise
    receipt = {
        "bundle": bundle,
        "name": name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "script_sha256": hashlib.sha256(script).hexdigest(),
        "submission": "PREPARED",
        **made["receipt"],
        "slurm_check": {
            "result": "accepted" if accepted is None else "unavailable",
            "checked": _now(),
        },
    }
    _save(directory / "receipt.json", receipt)
    return {**receipt, "script": made["script"]}


def _result(directory, receipt):
    """(file name, contents) of a finished job's verified output."""
    stem = Path(receipt["name"]).stem
    if receipt.get("program") == "orca":
        data = _read(directory / f"{stem}.out")
        if not orca_job.finished(data):
            raise ValueError("ORCA output is incomplete or reports an error")
        return f"{stem}.out", data
    data = _read(directory / f"{stem}.log")
    if (
        data.count(b"Normal termination of Gaussian") < receipt["stages"]
        or b"Error termination" in data
    ):
        raise ValueError("Gaussian output is incomplete or reports an error")
    return f"{stem}.log", data


def handle(request, root=None):
    """Process exactly one explicit operation; never retry a submission."""
    if os.name != "posix":
        raise ValueError("The Inkly TENSOR endpoint requires the Linux HPC")
    if not isinstance(request, dict):
        raise ValueError("Expected a JSON request object")
    bundle = request.get("bundle", "")
    if not isinstance(bundle, str) or not re.fullmatch(r"[0-9a-f]{32}", bundle):
        raise ValueError("Invalid bundle ID")
    action = request.get("action")
    if action not in CAPABILITIES:
        raise ValueError("Unsupported operation")
    if action == "version":
        # Read-only and bundle-independent: no files, locks or Slurm calls.
        from inkly import __version__

        return {
            "bundle": bundle,
            "version": __version__,
            "capabilities": [*CAPABILITIES, *PROGRAMS],
        }
    if action == "cluster":
        # Bundle-independent. Reads the saved check; "probe": true first runs
        # the fixed read-only checks again and saves them.
        from inkly.discovery.report import cluster_report

        fresh = request.get("probe", False)
        if type(fresh) is not bool:
            raise ValueError("probe must be true or false")
        return {"bundle": bundle, **cluster_report(fresh)}
    if action == "jobs":
        # Read-only listing of recorded handoffs; never creates the store.
        return {
            "bundle": bundle,
            **list_jobs(
                _scheduler, Path.home(), root or Path.home() / ".inkly" / "tensor"
            ),
        }
    if action == "statuses":
        # Read-only states of many handoffs, for a watch over a large batch.
        return {
            "bundle": bundle,
            "statuses": statuses(
                _scheduler,
                Path.home(),
                root or Path.home() / ".inkly" / "tensor",
                request.get("bundles"),
            ),
        }
    if action == "job_details":
        return job_details(
            root or Path.home() / ".inkly" / "tensor", bundle, _scheduler
        )
    root = private_directory(root or Path.home() / ".inkly" / "tensor")
    directory = root / bundle
    if action == "prepare":
        name = request["name"]
        data = base64.b64decode(request["data"], validate=True)
        if not data or len(data) > MAX_INPUT:
            raise ValueError("Input must be nonempty and at most 5 MiB")
        if isinstance(name, str) and name.lower().endswith(".inp"):
            return _prepare_orca(directory, request, data)
        stages = _validate_input(data)
        profile = resolve_cluster_profile()
        facts = access = None
        if profile is None and not _profile_chosen_explicitly():
            facts, access = discovery_store.load()
            if facts is not None:
                try:
                    profile = discovered_profile(
                        facts,
                        access,
                        discovery_store.load_recipes(facts["cluster"]),
                    )
                except NoDiscoveredProfile as error:
                    raise ValueError(str(error)) from None
        if profile is None:
            raise ValueError(
                "No cluster profile matches this HPC. Inkly includes one for "
                "Cuttlefish. For another Slurm cluster, run `ink cluster probe` "
                "on the HPC so Inkly can learn it, or add a profile to "
                "~/.inkly/cluster_profiles/ (see docs/CLUSTER_PROFILES.md)."
            )
        spec, resources = _resource_preview(data, request, profile)
        digest = hashlib.sha256(data).hexdigest()
        placement = {}
        if profile.get("discovered"):
            hours = resources["hours"]
            if type(hours) is not int:
                raise ValueError("hours must be an integer from 1 to 336")
            placement = choose_settings(
                facts,
                access,
                cpus=spec.cpus,
                memory_mib=spec.slurm_memory_mib,
                hours=hours,
            )
        script = generate_sbatch(
            spec,
            profile,
            tensor_output=True,
            input_sha256=digest,
            hours=resources["hours"],
            partition=placement.get("partition"),
            account=placement.get("account"),
            qos=placement.get("qos"),
        )
        # Exclusive creation makes interrupted preparation safe to identify.
        directory.mkdir(mode=0o700)
        private_directory(directory)
        _write(directory / name, data)
        _write(directory / "job.sbatch", script.encode())
        accepted = None
        if profile.get("discovered"):
            # Settings no person has checked on this cluster: ask Slurm now,
            # while nothing exists to clean up but this folder.
            try:
                accepted = script_revision.test_only(
                    _scheduler, directory, "job.sbatch", f"inkly:{bundle}"
                )
            except ValueError:
                shutil.rmtree(directory)
                raise
        receipt = {
            "bundle": bundle,
            "name": name,
            "sha256": digest,
            "script_sha256": hashlib.sha256(script.encode()).hexdigest(),
            "stages": stages,
            "submission": "PREPARED",
            "resources": resources,
        }
        if profile.get("discovered"):
            gaussian = profile["software"]["gaussian"]
            receipt["cluster_basis"] = {
                "source": "discovered",
                "cluster": profile["name"],
                "checked": profile.get("verified_on"),
                "partition": placement["partition"],
                "account": placement["account"],
                "qos": placement["qos"],
                "module": gaussian["advertised_default_module"],
                "module_is_cluster_default": gaussian["module_is_cluster_default"],
                "partition_rules_known": placement["usable"] == "yes",
            }
            receipt["first_run"] = gaussian["runtime_verified"] is not True
            receipt["slurm_check"] = {
                "result": "accepted" if accepted is None else "unavailable",
                "checked": _now(),
            }
        _save(directory / "receipt.json", receipt)
        return {**receipt, "script": script}

    if not directory.is_dir():
        raise ValueError("Unknown bundle; prepare a new input first")
    private_directory(directory)
    with history_lock(directory, "submission"):
        receipt = json.loads(_read(directory / "receipt.json"))
        if action == "submit":
            if request.get("confirm") is not True:
                raise ValueError("Submission requires explicit confirmation")
            if receipt["submission"] != "PREPARED":
                raise ValueError(
                    "Already attempted; check status, never blindly resubmit"
                )
            if (
                receipt.get("first_run")
                and request.get("confirm_first_run") is not True
            ):
                raise ValueError(
                    f"This is the first {program_name(receipt)} job Inkly would run on this "
                    "cluster, using settings it discovered rather than ones "
                    "checked by a person. Review the script and confirm the "
                    "first run (confirm_first_run) to submit it."
                )
            prepared = [(receipt["name"], "sha256"), ("job.sbatch", "script_sha256")]
            if "run_sha256" in receipt:
                prepared.append((orca_job.RUN_NAME, "run_sha256"))
            for name, key in prepared:
                if hashlib.sha256(_read(directory / name)).hexdigest() != receipt[key]:
                    raise ValueError("Prepared input or script changed; prepare again")
            # Persist uncertainty BEFORE calling Slurm. A disconnect/timeout must
            # not allow a second sbatch, even if its response was never received.
            receipt["submission"] = "SUBMISSION_UNKNOWN"
            receipt["submit_attempted_at"] = _now()
            _save(directory / "receipt.json", receipt)
            result = _scheduler(
                ["sbatch", "--parsable", f"--comment=inkly:{bundle}", "job.sbatch"],
                directory,
            )
            match = re.fullmatch(r"([0-9]+)(?:;[A-Za-z0-9_.-]+)?\s*", result.stdout)
            if result.returncode != 0 or not match:
                _refused(directory, receipt, result)
                raise ValueError(
                    "Submission unconfirmed; inspect squeue before any new attempt"
                )
            receipt.update(job_id=match[1], submission="SUBMITTED")
            receipt.pop("submit_refused", None)
            _save(directory / "receipt.json", receipt)
            return receipt
        if action == "cancel":
            return _cancel(directory, receipt, request)
        if action == "revise_script":
            return _revise(directory, receipt, request)
        if action == "check_submission":
            return _check_submission(directory, receipt, request)
        if action == "input":
            # The researcher's own prepared input, unchanged, so Desktop on
            # another computer can keep a copy beside the returned result.
            data = _read(directory / receipt["name"], MAX_INPUT)
            if hashlib.sha256(data).hexdigest() != receipt["sha256"]:
                raise ValueError(
                    "The prepared input changed on the HPC; it was not copied"
                )
            return {
                "bundle": bundle,
                "name": receipt["name"],
                "sha256": receipt["sha256"],
                "data": base64.b64encode(data).decode("ascii"),
            }
        status = _state(directory, receipt)
        response = {**receipt, **status}
        if action == "status":
            if receipt["submission"] == "PREPARED":
                response["script"] = _read(directory / "job.sbatch").decode("utf-8")
                if receipt.get("script_edited"):
                    response["generated_script"] = _read(
                        directory / "job.sbatch.generated"
                    ).decode("utf-8")
            return response
        if status != {"state": "COMPLETED", "exit_code": "0:0"}:
            raise ValueError(
                "Output is unavailable until Slurm reports COMPLETED / 0:0"
            )
        name, data = _result(directory, receipt)
        _remember_run(receipt)
        return {
            "bundle": bundle,
            "name": name,
            "sha256": hashlib.sha256(data).hexdigest(),
            "data": base64.b64encode(data).decode("ascii"),
        }


def _reply(raw, diagnostics=None):
    try:
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Request exceeds transfer limit")
        request = json.loads(raw)
        if isinstance(request, dict) and diagnostics is not None:
            try:
                diagnostics.accept(request.get("desktop_diagnostics"))
            except Exception:
                pass  # Metadata never changes an operation or causes its retry.
        response = (
            {}
            if isinstance(request, dict)
            and request.get("action") == "desktop_diagnostics"
            else handle(request)
        )
        print(json.dumps({"ok": True, **response}), flush=True)
        return 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        # Never echo a payload, research input, scheduler output or traceback.
        message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(json.dumps({"ok": False, "error": message}), flush=True)
        return 1


def main(session=False):
    from inkly.core.desktop_diagnostics import RemoteDesktopDiagnostics

    diagnostics = RemoteDesktopDiagnostics()
    limit = 8 * 1024 * 1024 + 1
    try:
        if not session:
            return _reply(sys.stdin.buffer.read(limit), diagnostics)
        # A single authenticated OpenSSH process carries the explicit operations.
        # Closing it does not cancel a submitted job or discard its durable receipt.
        while True:
            raw = sys.stdin.buffer.readline(limit)
            if not raw:
                return 0
            result = _reply(raw, diagnostics)
            if len(raw) >= limit:
                return result
    finally:
        diagnostics.close()


if __name__ == "__main__":
    raise SystemExit(main())
