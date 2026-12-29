"""The acceptance test harness for the interpreter, with a pretend model."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

from tests.test_cluster_interpret import CHECKS, shell
from tests.test_cluster_probe import load_cluster


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC side is Linux-only")
PATH = (
    Path(__file__).resolve().parents[1] / "benchmarks/cluster/interpret_acceptance.py"
)
spec = importlib.util.spec_from_file_location("interpret_acceptance", PATH)
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)


def correct_model(prompt):
    """Answers every open question correctly, from what the lookups show."""
    if "Lookup show" not in prompt:
        return json.dumps(
            {
                "lookup": [
                    {"kind": "show", "module": "orca/6.0.1"},
                    {"kind": "show", "module": "gaussian/g16.C02"},
                ]
            }
        )
    answers = []
    if "orca_module" in prompt:
        answers.append(
            ("orca_module", "orca/6.0.1", 'prepend_path("PATH","/apps/orca/6.0.1")')
        )
    if "gaussian_module" in prompt:
        answers.append(
            (
                "gaussian_module",
                "gaussian/g16.C02",
                'prepend_path("PATH","/apps/gaussian/C02/g16")',
            )
        )
    if "orca_needs" in prompt:
        answers.append(("orca_needs", "openmpi/4.1.6", 'depends_on("openmpi/4.1.6")'))
    return json.dumps(
        {"proposals": [{"field": f, "value": v, "evidence": e} for f, v, e in answers]}
    )


def wrong_model(prompt):
    return json.dumps(
        {
            "proposals": [
                {
                    "field": "orca_module",
                    "value": "orca/5.0.4",
                    "evidence": 'whatis("ORCA 6.0.1")',
                }
            ]
        }
    )


def setup(monkeypatch):
    facts, _, _ = load_cluster("riverbend", monkeypatch)
    from inkly.discovery import environment

    monkeypatch.setattr(
        environment, "_group_name", lambda gid: {5001: "g16users"}.get(gid)
    )
    run_shell, _ = shell(monkeypatch)
    return facts, {"run_shell": run_shell, **CHECKS}


def test_hiding_removes_exactly_what_a_correct_model_must_restore(monkeypatch):
    facts, _ = setup(monkeypatch)[0], None
    hidden, expected = acceptance.hide(facts, "modules")
    assert sorted(expected) == ["gaussian_module", "orca_module"]
    assert "gaussian" not in hidden["programs"] and "orca" not in hidden["programs"]
    assert "gaussian" in facts["programs"]  # the original is untouched
    hidden, expected = acceptance.hide(facts, "details")
    assert sorted(expected) == ["gaussian_license_group", "orca_needs"]
    assert hidden["programs"]["orca"]["needs"] == []


def test_a_model_that_answers_correctly_ships(monkeypatch):
    facts, kw = setup(monkeypatch)
    report = acceptance.run_acceptance(facts, correct_model, 2, ("modules",), **kw)
    runs = report["modules"]["runs"]
    assert all(r["wrong"] == [] and r["missed"] == [] for r in runs)
    final = acceptance.verdict(report)
    assert final["ship"] and final["right"] == 4 and final["wrong"] == 0


def test_one_wrong_answer_or_a_slow_run_blocks_shipping():
    run = {"right": ["a"], "wrong": [], "seconds": 30.0}
    assert acceptance.verdict({"s": {"runs": [run]}})["ship"] is True
    wrong = acceptance.verdict({"s": {"runs": [run, {**run, "wrong": ["b"]}]}})
    assert not wrong["ship"] and "1 wrong answer" in wrong["reasons"][0]
    slow = acceptance.verdict({"s": {"runs": [{**run, "seconds": 121.0}]}})
    assert not slow["ship"] and "121.0 s" in slow["reasons"][0]


def test_a_listed_but_different_version_is_not_scored_wrong(monkeypatch):
    facts, kw = setup(monkeypatch)
    report = acceptance.run_acceptance(facts, wrong_model, 1, ("modules",), **kw)
    run = report["modules"]["runs"][0]
    # orca/5.0.4 is a real version on this cluster, so it is not a wrong answer;
    # the evidence does not support it, so Inkly's checks still reject it.
    assert run["wrong"] == [] and run["right"] == []
    assert run["rejected"]


def test_a_model_that_adds_nothing_does_not_ship(monkeypatch):
    facts, kw = setup(monkeypatch)
    report = acceptance.run_acceptance(
        facts, lambda prompt: '{"proposals": []}', 1, ("modules",), **kw
    )
    final = acceptance.verdict(report)
    assert not final["ship"] and "no correct answers" in final["reasons"][0]
    assert acceptance.verdict({}) == {
        "ship": False,
        "right": 0,
        "wrong": 0,
        "slowest_seconds": 0,
        "reasons": ["nothing was tested"],
    }


def test_judging_compares_with_what_the_probe_found(monkeypatch):
    facts = setup(monkeypatch)[0]
    truth = facts["programs"]["gaussian"]
    good = {
        "field": "gaussian_module",
        "value": truth["default"],
        "details": {"install": {"license_group": truth["license_group"]}},
    }
    assert acceptance.judge(good, truth)
    assert not acceptance.judge(
        {**good, "details": {"install": {"license_group": "other"}}}, truth
    )
    assert not acceptance.judge({**good, "value": "gaussian/old"}, truth)
    assert acceptance.judge({"field": "orca_needs", "value": "a"}, ["a", "b"])
    assert not acceptance.judge({"field": "orca_needs", "value": "c"}, ["a", "b"])
    assert acceptance.judge({"field": "gaussian_license_group", "value": "g"}, "g")


def test_an_answer_the_probe_never_had_is_scored_wrong_not_a_crash():
    """A model that accepts a program the cluster lacks is wrong, and says so."""
    accepted = [
        {"field": "orca_module", "value": "orca/9.9", "details": {}},
    ]
    result = {
        "status": "ok",
        "accepted": accepted,
        "rejected": [],
        "lookups": [],
    }
    scored = acceptance.score(result, {"gaussian_module": {"modules": []}}, 1.0)
    assert scored["right"] == [] and scored["wrong"] == ["orca_module"]
    assert scored["missed"] == ["gaussian_module"]
    assert "not an answer the probe had" in scored["wrong_why"][0]


def test_a_wrong_module_is_explained_without_naming_a_group():
    expected = {
        "gaussian_module": {"modules": ["gaussian/g16.C02"], "license_group": "secret"}
    }
    other = {"field": "gaussian_module", "value": "gaussian/g99", "details": {}}
    assert "not one of the probe's modules" in acceptance.why_wrong(other, expected)
    same = {
        "field": "gaussian_module",
        "value": "gaussian/g16.C02",
        "details": {"install": {"license_group": "other"}},
    }
    text = acceptance.why_wrong(same, expected)
    assert "different license group" in text and "secret" not in text
    assert "other" not in text.replace("different", "")
