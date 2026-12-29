#!/usr/bin/env python3
"""Acceptance test for the optional model in ``ink cluster interpret``.

The model layer ships only if it adds correct answers, gives no wrong answer
that passes Inkly's checks, and costs about two minutes at most per run.

On a real cluster the read-only probe already finds everything, so there is
nothing for a model to add. This test therefore hides answers the probe found
and asks the model to fill them back in, then scores it against what the probe
found (the probe's results were checked against a hand-made answer key).

    hide "modules":  Gaussian and ORCA module names (and, through the install
                     folder, the license group and ORCA's needs)
    hide "details":  ORCA's MPI module and Gaussian's license group

It calls the model directly, not through ``ink``, so nothing reaches
conversation logging, and it writes nothing. Output names modules but never a
group name or a person.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from inkly.discovery import interpret  # noqa: E402
from inkly.discovery import probe as probe_module  # noqa: E402

MAX_SECONDS_PER_RUN = 120
SCENARIOS = ("modules", "details")


def _stable(facts: dict) -> str:
    """The probe's result without the time, to compare two runs."""
    copied = {key: value for key, value in facts.items() if key != "probed_at"}
    return json.dumps(copied, sort_keys=True, default=str)


def hide(facts: dict, scenario: str) -> tuple[dict, dict]:
    """(facts with answers removed, what a correct model would answer)."""
    hidden = copy.deepcopy(facts)
    programs = hidden["programs"]
    truth = facts["programs"]
    expected = {}
    if scenario == "modules":
        for name in ("gaussian", "orca"):
            if name in programs:
                expected[f"{name}_module"] = truth[name]
                del programs[name]
    else:
        orca = programs.get("orca")
        if orca and orca.get("needs"):
            expected["orca_needs"] = truth["orca"]["needs"]
            orca["needs"] = []
        gaussian = programs.get("gaussian")
        if gaussian and gaussian.get("license_group"):
            expected["gaussian_license_group"] = gaussian["license_group"]
            gaussian.pop("license_group")
            gaussian.pop("install_dir", None)
    return hidden, expected


def judge(item: dict, truth) -> bool:
    """Whether one accepted answer matches what the probe found."""
    field, value = item["field"], item["value"]
    if field in ("gaussian_module", "orca_module"):
        if value not in truth["modules"]:
            return False
        install = (item.get("details") or {}).get("install") or {}
        if field == "gaussian_module" and install.get("license_group") != truth.get(
            "license_group"
        ):
            return False
        return True
    if field == "orca_needs":
        return value in truth
    return value == truth


# Only module questions show the model's quote: a license-group quote could
# hold a group name, and this report never prints one.
QUOTED = ("gaussian_module", "orca_module", "orca_needs")


def _rejection(item: dict) -> str:
    text = f"{item['field']}: {item['reason']}"
    quote = item.get("evidence")
    if item.get("field") in QUOTED and isinstance(quote, str) and quote:
        text += f" (it quoted: {' '.join(quote.split())[:100]!r}, answer {str(item.get('value'))[:60]!r})"
    return text


def why_wrong(item: dict, expected: dict) -> str:
    """Why an accepted answer was judged wrong. Never names a group."""
    field, value = item["field"], item["value"]
    if field not in expected:
        return f"{field}: not an answer the probe had ({value!r})"
    truth = expected[field]
    if field in ("gaussian_module", "orca_module"):
        if value not in truth["modules"]:
            return f"{field}: {value!r} is not one of the probe's modules"
        return f"{field}: {value!r} has a different license group than the probe's"
    return f"{field}: differs from the probe's answer"


def score(result: dict, expected: dict, seconds: float) -> dict:
    right = [
        i["field"]
        for i in result["accepted"]
        if i["field"] in expected and judge(i, expected[i["field"]])
    ]
    wrong = [i["field"] for i in result["accepted"] if i["field"] not in right]
    return {
        "wrong_why": [
            why_wrong(i, expected) for i in result["accepted"] if i["field"] in wrong
        ],
        "status": result["status"],
        "right": right,
        "wrong": wrong,
        "missed": sorted(set(expected) - set(right) - set(wrong)),
        "rejected": [_rejection(i) for i in result["rejected"]],
        "lookups": len(result["lookups"]),
        "seconds": round(seconds, 1),
    }


def run_acceptance(facts: dict, generate, runs: int, scenarios=SCENARIOS, **kw) -> dict:
    report = {}
    for scenario in scenarios:
        hidden, expected = hide(facts, scenario)
        if not expected:
            report[scenario] = {"skipped": "the probe found nothing to hide"}
            continue
        scored = []
        for _ in range(runs):
            started = time.monotonic()
            result = interpret.run(hidden, generate, **kw)
            scored.append(score(result, expected, time.monotonic() - started))
        report[scenario] = {"expected": sorted(expected), "runs": scored}
    return report


def verdict(report: dict) -> dict:
    scored = [r for item in report.values() for r in item.get("runs", [])]
    right = sum(len(r["right"]) for r in scored)
    wrong = sum(len(r["wrong"]) for r in scored)
    slowest = max((r["seconds"] for r in scored), default=0)
    reasons = []
    if not scored:
        reasons.append("nothing was tested")
    if wrong:
        reasons.append(f"{wrong} wrong answer(s) passed Inkly's checks")
    if scored and not right:
        reasons.append("the model added no correct answers")
    if slowest > MAX_SECONDS_PER_RUN:
        reasons.append(f"a run took {slowest} s (limit {MAX_SECONDS_PER_RUN} s)")
    return {
        "ship": not reasons,
        "right": right,
        "wrong": wrong,
        "slowest_seconds": slowest,
        "reasons": reasons,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runs", type=int, default=5, help="model runs per scenario")
    parser.add_argument("--scenario", choices=SCENARIOS, help="only one scenario")
    arguments = parser.parse_args(argv)

    first, _ = probe_module.probe()
    second, _ = probe_module.probe()
    same = _stable(first) == _stable(second)
    print(f"Probe run twice, identical: {'yes' if same else 'NO'}")
    if not first.get("scheduler", {}).get("supported"):
        print("Slurm was not found here; nothing to test.")
        return 1

    from inkly.discovery.cli import _load_backend

    loaded = _load_backend()
    if loaded is None:
        print("No language model is configured.")
        return 1
    backend, model = loaded
    scenarios = (arguments.scenario,) if arguments.scenario else SCENARIOS
    report = run_acceptance(
        first,
        lambda prompt: backend.generate(prompt, stream=False),
        arguments.runs,
        scenarios,
        max_prompt=backend.max_prompt_length(),
    )
    for scenario, item in report.items():
        print(f"\nScenario {scenario}")
        if "skipped" in item:
            print(f"  skipped: {item['skipped']}")
            continue
        print(f"  expected answers: {', '.join(item['expected'])}")
        for number, run in enumerate(item["runs"], 1):
            print(
                f"  run {number}: {run['status']}, right {len(run['right'])}, "
                f"wrong {len(run['wrong'])}, missed {len(run['missed'])}, "
                f"{run['lookups']} lookups, {run['seconds']} s"
            )
            for line in run["wrong_why"]:
                print(f"    WRONG {line}")
            for line in run["rejected"]:
                print(f"    rejected {line}")
    final = verdict(report)
    print(f"\nModel: {model}")
    print(json.dumps(final, indent=2))
    return 0 if final["ship"] and same else 2


if __name__ == "__main__":
    raise SystemExit(main())
