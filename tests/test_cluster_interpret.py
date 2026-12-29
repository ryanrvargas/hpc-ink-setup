"""The optional model that fills gaps in a cluster check, and its safeguards.

The model here is a plain function that returns canned replies, and every
cluster is made up.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from inkly.discovery import cli, environment, interpret, store
from tests.test_cluster_probe import load_cluster


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC side is Linux-only")
CLUSTERS = Path(__file__).resolve().parent / "fixtures/clusters"

ORCA_SHOW = (CLUSTERS / "riverbend/module_show/orca__6.0.1.txt").read_text()
GAUSSIAN_SHOW = (CLUSTERS / "riverbend/module_show/gaussian__g16.C02.txt").read_text()
SEARCH_ORCA = "orca/5.0.4\norca/6.0.1\n"


class Model:
    """Replies one canned answer per call and keeps the prompts it was sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


def shell(monkeypatch):
    """A fake login shell that answers only the fixed lookup scripts."""
    calls = []

    def run_shell(script, argument=None):
        assert script in environment.SCRIPTS
        calls.append((script, argument))
        assert environment.MODULE_ARGUMENT.fullmatch(argument)
        if script == "module_show":
            text = {
                "orca/6.0.1": ORCA_SHOW,
                "gaussian/g16.C02": GAUSSIAN_SHOW,
            }.get(argument)
            if text is None:
                return environment.ShellResult(script, "failed", shown_command=script)
            return environment.ShellResult(script, "ok", text, script)
        assert script == "module_search_lmod"
        return environment.ShellResult(script, "ok", SEARCH_ORCA, script)

    return run_shell, calls


def facts_without(monkeypatch, *programs, keep_install=False):
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    for name in programs:
        facts["programs"].pop(name, None)
    if keep_install is False and "gaussian" in facts["programs"]:
        pass
    return facts, access


REAL_RUN = interpret.run
CHECKS = {
    "stat": lambda path: SimpleNamespace(
        st_mode={"/apps/gaussian/C02/g16": 16872}[path],
        st_gid=5001,
    ),
    "isfile": lambda path: path == "/apps/orca/6.0.1/orca",
    "executable": lambda path: True,
    "group_exists": lambda name: name == "g16users",
    "my_groups": ["alice", "g16users"],
    "identity": ("alice", "/home/alice"),
}


def ask_for_orca():
    return [
        {"lookup": [{"kind": "search", "word": "orca"}]},
        {"lookup": [{"kind": "show", "module": "orca/6.0.1"}]},
        {
            "proposals": [
                {
                    "field": "orca_module",
                    "value": "orca/6.0.1",
                    "evidence": 'prepend_path("PATH","/apps/orca/6.0.1")',
                }
            ]
        },
    ]


def run(facts, model, monkeypatch, **extra):
    run_shell, calls = shell(monkeypatch)
    result = interpret.run(
        facts,
        model,
        run_shell=run_shell,
        now=lambda: "2026-12-29T22:00:00Z",
        **{**CHECKS, **extra},
    )
    return result, calls


@pytest.fixture(autouse=True)
def group_names(monkeypatch):
    monkeypatch.setattr(
        environment, "_group_name", lambda gid: {5001: "g16users"}.get(gid)
    )


# --- What is open ----------------------------------------------------------------


def test_nothing_is_asked_when_the_probe_found_everything(monkeypatch):
    facts, _ = facts_without(monkeypatch)
    assert interpret.find_unknowns(facts) == []
    model = Model()
    result, calls = run(facts, model, monkeypatch)
    assert result["status"] == "nothing_to_ask" and not model.prompts and not calls


def test_open_questions_come_from_what_the_probe_could_not_find(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca", "gaussian")
    assert interpret.find_unknowns(facts) == ["gaussian_module", "orca_module"]
    facts, _ = facts_without(monkeypatch)
    facts["programs"]["orca"]["needs"] = []
    del facts["programs"]["gaussian"]["install_dir"]
    del facts["programs"]["gaussian"]["license_group"]
    assert interpret.find_unknowns(facts) == ["orca_needs", "gaussian_license_group"]


def test_no_questions_without_a_module_system_or_slurm(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    facts["modules"]["system"] = None
    assert interpret.find_unknowns(facts) == []
    assert interpret.find_unknowns({"scheduler": {"supported": False}}) == []


# --- A good run ------------------------------------------------------------------


def test_the_model_looks_things_up_and_a_checked_answer_is_accepted(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    model = Model(*ask_for_orca())
    result, calls = run(facts, model, monkeypatch)
    assert result["status"] == "ok"
    assert [item["field"] for item in result["accepted"]] == ["orca_module"]
    answer = result["accepted"][0]
    assert answer["value"] == "orca/6.0.1"
    assert answer["details"] == {"needs": ["openmpi/4.1.6"]}
    assert "runnable orca" in answer["note"]
    assert calls == [
        ("module_search_lmod", "orca"),
        ("module_show", "orca/6.0.1"),
    ]
    assert [(item["kind"], item["by"]) for item in result["lookups"]] == [
        ("search", "model"),
        ("show", "model"),
    ]
    assert result["rejected"] == []


def test_a_bare_program_name_resolves_to_the_clusters_default(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    model = Model(
        {"lookup": [{"kind": "show", "module": "orca"}]},
        {
            "proposals": [
                {
                    "field": "orca_module",
                    "value": "orca",
                    "evidence": 'whatis("ORCA 6.0.1")',
                }
            ]
        },
    )
    result, calls = run(facts, model, monkeypatch)
    assert calls == [("module_show", "orca/6.0.1")]
    assert result["accepted"][0]["value"] == "orca/6.0.1"


def test_gaussian_is_checked_against_its_install_folder(monkeypatch):
    facts, _ = facts_without(monkeypatch, "gaussian")
    model = Model(
        {"lookup": [{"kind": "show", "module": "gaussian/g16.C02"}]},
        {
            "proposals": [
                {
                    "field": "gaussian_module",
                    "value": "gaussian/g16.C02",
                    "evidence": 'prepend_path("PATH","/apps/gaussian/C02/g16")',
                }
            ]
        },
    )
    result, _ = run(facts, model, monkeypatch)
    install = result["accepted"][0]["details"]["install"]
    assert install["install_dir"] == "/apps/gaussian/C02/g16"
    assert install["license_group"] == "g16users"
    assert install["scratch"] == "/tmp"


def test_an_mpi_module_and_a_license_group_can_be_proposed(monkeypatch):
    facts, _ = facts_without(monkeypatch)
    facts["programs"]["orca"]["needs"] = []
    del facts["programs"]["gaussian"]["install_dir"]
    del facts["programs"]["gaussian"]["license_group"]
    model = Model(
        {
            "proposals": [],
        }
    )
    model = Model(
        {"lookup": [{"kind": "show", "module": "orca/6.0.1"}]},
        {
            "proposals": [
                {
                    "field": "orca_needs",
                    "value": "openmpi/4.1.6",
                    "evidence": 'depends_on("openmpi/4.1.6")',
                },
                {
                    "field": "gaussian_license_group",
                    "value": "g16users",
                    "evidence": 'whatis("ORCA 6.0.1") group g16users',
                },
            ]
        },
    )
    result, _ = run(facts, model, monkeypatch)
    # The group line is not in any lookup result, so only the MPI answer passes.
    assert [item["field"] for item in result["accepted"]] == ["orca_needs"]
    assert (
        result["rejected"][0]["reason"] == "the evidence was not in the lookup results"
    )


def test_a_license_group_needs_evidence_and_a_real_group(monkeypatch):
    facts, _ = facts_without(monkeypatch)
    del facts["programs"]["gaussian"]["install_dir"]
    del facts["programs"]["gaussian"]["license_group"]
    help_text = environment.ShellResult(
        "module_show",
        "ok",
        "help([[Only members of group g16users may run this.]])\n",
        "x",
    )

    def run_shell(script, argument=None):
        return help_text

    reply = {
        "field": "gaussian_license_group",
        "value": "g16users",
        "evidence": "help([[Only members of group g16users may run this.]])",
    }
    model = Model(
        {"lookup": [{"kind": "show", "module": "gaussian/g16.C02"}]},
        {"proposals": [reply, {**reply, "value": "nogroup"}]},
    )
    result = interpret.run(facts, model, run_shell=run_shell, **CHECKS)
    assert [item["value"] for item in result["accepted"]] == ["g16users"]
    assert result["accepted"][0]["details"] == {"member": True}
    assert "you belong to it" in result["accepted"][0]["note"]
    assert result["rejected"][0]["reason"] == "the evidence does not mention the group"


# --- What is refused ----------------------------------------------------------------


def proposal_result(monkeypatch, proposal, facts=None):
    facts = facts or facts_without(monkeypatch, "orca")[0]
    model = Model(
        {"lookup": [{"kind": "show", "module": "orca/6.0.1"}]},
        {"proposals": [proposal]},
    )
    result, _ = run(facts, model, monkeypatch)
    return result


@pytest.mark.parametrize(
    "proposal,reason",
    [
        (
            {
                "field": "orca_module",
                "value": "orca/9.9",
                "evidence": 'prepend_path("PATH","/apps/orca/6.0.1")',
            },
            "that module is not on the cluster's list",
        ),
        (
            {
                "field": "orca_module",
                "value": "xtb/6.7.1",
                "evidence": 'prepend_path("PATH","/apps/orca/6.0.1")',
            },
            "the module did not appear in any lookup result",
        ),
        (
            {
                "field": "gaussian_module",
                "value": "gaussian/g16.C02",
                "evidence": 'prepend_path("PATH","/apps/orca/6.0.1")',
            },
            "that question is not open",
        ),
        (
            {"field": "partition", "value": "gpu", "evidence": "x" * 20},
            "that question is not open",
        ),
        (
            {"field": "orca_module", "value": 7, "evidence": "x" * 20},
            "no answer given",
        ),
    ],
)
def test_a_proposal_that_fails_a_check_is_rejected(monkeypatch, proposal, reason):
    result = proposal_result(monkeypatch, proposal)
    assert result["accepted"] == []
    assert result["rejected"][0]["reason"] == reason


@pytest.mark.parametrize(
    "quote",
    [
        "sure",
        "Lookup search orca:",
        "prepend_path PATH /somewhere/else/orca",
        None,
        "x" * 500,
    ],
)
def test_a_module_the_model_was_shown_is_kept_with_the_line_that_names_it(
    monkeypatch, quote
):
    """The model's own quote is for reading; what counts is the module in a lookup."""
    proposal = {"field": "orca_module", "value": "orca/6.0.1", "evidence": quote}
    result = proposal_result(monkeypatch, proposal)
    assert [item["value"] for item in result["accepted"]] == ["orca/6.0.1"]
    evidence = result["accepted"][0]["evidence"]
    assert "orca" in evidence.lower() and evidence != quote
    assert len(evidence) <= interpret.EVIDENCE_CHARS[1]


def test_a_good_quote_is_kept_as_the_model_gave_it(monkeypatch):
    quote = 'prepend_path("PATH","/apps/orca/6.0.1")'
    proposal = {"field": "orca_module", "value": "orca/6.0.1", "evidence": quote}
    result = proposal_result(monkeypatch, proposal)
    assert result["accepted"][0]["evidence"] == quote


def test_a_module_that_was_never_shown_is_rejected_even_if_listed(monkeypatch):
    """A listed module still needs to have appeared in a lookup result."""
    facts, _ = facts_without(monkeypatch, "orca")
    model = Model(
        {"lookup": [{"kind": "show", "module": "xtb/6.7.1"}]},
        {"proposals": [{"field": "orca_module", "value": "orca/6.0.1"}]},
    )
    result, _ = run(facts, model, monkeypatch)
    assert result["accepted"] == []
    assert result["rejected"][0]["reason"] == (
        "the module did not appear in any lookup result"
    )


def test_a_license_group_still_needs_an_exact_quote(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    del facts["programs"]["gaussian"]["license_group"]
    del facts["programs"]["gaussian"]["install_dir"]
    model = Model(
        {"lookup": [{"kind": "show", "module": "gaussian/g16.C02"}]},
        {
            "proposals": [
                {
                    "field": "gaussian_license_group",
                    "value": "g16users",
                    "evidence": "Lookup show gaussian:",
                }
            ]
        },
    )
    result, _ = run(facts, model, monkeypatch)
    assert result["accepted"] == []
    assert result["rejected"][0]["reason"] in (
        "the evidence was not in the lookup results",
        "the evidence does not mention the group",
    )


def test_a_module_without_a_runnable_program_is_rejected(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    model = Model(*ask_for_orca())
    result, _ = run(facts, model, monkeypatch, isfile=lambda path: False)
    assert result["rejected"][0]["reason"] == "no runnable orca was found on its PATH"


def test_an_mpi_answer_must_be_an_mpi_module(monkeypatch):
    facts, _ = facts_without(monkeypatch)
    facts["programs"]["orca"]["needs"] = []
    result = proposal_result(
        monkeypatch,
        {
            "field": "orca_needs",
            "value": "orca/6.0.1",
            "evidence": 'prepend_path("PATH","/apps/orca/6.0.1")',
        },
        facts,
    )
    assert result["rejected"][0]["reason"] == "it is not an MPI module"


def test_the_probe_s_own_findings_cannot_be_overridden(monkeypatch):
    facts, _ = facts_without(monkeypatch)
    saved = {
        "fingerprint": facts["fingerprint"],
        "answers": {
            "orca_module": {"value": "orca/5.0.4", "details": {}},
            "gaussian_module": {"value": "gaussian/other", "details": {}},
        },
    }
    assert interpret.apply_answers(facts, saved) == facts


def test_only_the_lookups_the_model_may_run_are_run(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    model = Model(
        {
            "lookup": [
                {"kind": "search", "word": "-rf"},
                {"kind": "search", "word": "a b"},
                {"kind": "search", "word": "x;id"},
                {"kind": "show", "module": "not/listed"},
                {"kind": "show", "module": "../../etc/passwd"},
                {"kind": "run", "command": "scancel 1"},
                "module show orca",
                {"kind": "search", "word": "orca"},
            ]
        },
        {"proposals": []},
    )
    result, calls = run(facts, model, monkeypatch)
    assert calls == [("module_search_lmod", "orca")]
    assert result["accepted"] == [] and result["status"] == "ok"
    assert "The lookup was refused" in model.prompts[1]


def test_the_model_gets_at_most_ten_lookups(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    searches = [{"kind": "search", "word": f"word{i}"} for i in range(25)]
    model = Model({"lookup": searches}, {"lookup": searches}, {"proposals": []})
    result, calls = run(facts, model, monkeypatch)
    assert len(calls) == interpret.MAX_LOOKUPS
    assert result["status"] == "no_answer"
    assert "No more lookups are allowed" in model.prompts[1]


def test_a_failing_or_garbled_model_changes_nothing(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    result, calls = run(facts, Model(RuntimeError("model is down")), monkeypatch)
    assert result["status"] == "model_failed" and "model is down" in result["error"]
    assert result["accepted"] == [] and not calls
    result, _ = run(facts, Model("I think it is orca"), monkeypatch)
    assert result["status"] == "unreadable_reply" and result["accepted"] == []


def test_a_model_that_only_looks_things_up_gets_a_last_chance(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    lookups = [{"lookup": [{"kind": "search", "word": f"w{i}"}]} for i in range(4)]
    model = Model(*lookups, {"proposals": []})
    result, _ = run(facts, model, monkeypatch)
    assert result["status"] == "ok" and len(model.prompts) == 5
    assert "No more lookups are allowed" in model.prompts[-1]


def test_one_answer_per_question_and_a_cap_on_proposals(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    good = {
        "field": "orca_module",
        "value": "orca/6.0.1",
        "evidence": 'prepend_path("PATH","/apps/orca/6.0.1")',
    }
    model = Model(
        {"lookup": [{"kind": "show", "module": "orca/6.0.1"}]},
        {"proposals": [good] * 3 + [{"field": "partition"}] * 30},
    )
    result, _ = run(facts, model, monkeypatch)
    assert len(result["accepted"]) == 1  # the repeats are not counted again
    assert len(result["rejected"]) == interpret.MAX_PROPOSALS - 3


# --- What the model sees ---------------------------------------------------------


def test_the_prompt_fits_the_limit_and_names_no_one(monkeypatch):
    facts, access = facts_without(monkeypatch, "orca")
    big = environment.ShellResult("module_search_lmod", "ok", "orca/1\n" * 3000, "x")

    def run_shell(script, argument=None):
        return big

    model = Model({"lookup": [{"kind": "search", "word": f"w{i}"}]} for i in range(1))
    model = Model(
        {
            "lookup": [
                {"kind": "search", "word": "a1"},
                {"kind": "search", "word": "a2"},
            ]
        },
        {"proposals": []},
    )
    interpret.run(facts, model, run_shell=run_shell, max_prompt=3000, **CHECKS)
    assert all(len(prompt) <= 3000 for prompt in model.prompts)
    everything = "\n".join(model.prompts)
    assert "alice" not in everything and "g16users" not in everything
    for account in access["accounts"]:
        assert account not in everything
    assert "orca_module" in model.prompts[0]
    assert model.prompts[-1].rstrip().endswith("Reply with one JSON object only.")


def test_long_lookup_output_keeps_the_useful_lines():
    lines = ["noise line %d" % i for i in range(400)] + ['setenv("X","/apps/orca")']
    kept = interpret._condense("\n".join(lines), 300)
    assert 'setenv("X","/apps/orca")' in kept and len(kept) <= 300


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"proposals": []}', {"proposals": []}),
        (
            'Sure! Here you go:\n```json\n{"lookup": [{"kind": "search", "word": "x"}]}\n```',
            {"lookup": [{"kind": "search", "word": "x"}]},
        ),
        ('{"a": "brace } in text"} trailing', {"a": "brace } in text"}),
        ('[1, 2] then {"b": {"c": 1}}', {"b": {"c": 1}}),
        ("no json here", None),
        ('{"broken": ', None),
        ("", None),
    ],
)
def test_the_reply_can_have_prose_around_the_json(text, expected):
    assert interpret.parse_reply(text) == expected


# --- Saved answers -----------------------------------------------------------------


def confirmed(result, monkeypatch=None):
    return interpret.saved_record(result, result["accepted"], "test-model", lambda: "T")


def test_confirmed_answers_fill_the_gap_and_are_marked_proposed(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    result, _ = run(facts, Model(*ask_for_orca()), monkeypatch)
    merged = interpret.apply_answers(facts, confirmed(result))
    orca = merged["programs"]["orca"]
    assert orca["default"] == "orca/6.0.1" and orca["modules"] == ["orca/6.0.1"]
    assert orca["level"] == "proposed" and orca["source"] == "interpreter"
    assert orca["needs"] == ["openmpi/4.1.6"]
    assert "orca" not in facts["programs"]  # the saved probe is untouched
    assert interpret.find_unknowns(merged) == []


def test_answers_for_an_older_cluster_state_are_ignored(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    result, _ = run(facts, Model(*ask_for_orca()), monkeypatch)
    saved = confirmed(result)
    facts["fingerprint"] = "changed"
    assert "orca" not in interpret.apply_answers(facts, saved)["programs"]
    assert interpret.apply_answers(facts, None) == facts


def test_saved_files_are_private_and_merged_when_loaded(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    facts, access = facts_without(monkeypatch, "orca")
    store.save(facts, access, "login1.riverbend.example.edu")
    result, _ = run(facts, Model(*ask_for_orca()), monkeypatch)
    path = store.save_interpretation("riverbend", confirmed(result))
    assert path.name == "riverbend.interpreted.json"
    assert path.stat().st_mode & 0o777 == 0o600
    loaded, _ = store.load("riverbend")
    assert loaded["programs"]["orca"]["level"] == "proposed"
    # A second saved cluster is still found without naming it.
    assert store.load()[0]["cluster"] == "riverbend"


def test_a_confirmed_license_group_records_whether_you_belong(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    facts, access = facts_without(monkeypatch)
    del facts["programs"]["gaussian"]["install_dir"]
    del facts["programs"]["gaussian"]["license_group"]
    access.pop("gaussian_license", None)
    store.save(facts, access, "login1.riverbend.example.edu")
    saved = {
        "fingerprint": facts["fingerprint"],
        "answers": {
            "gaussian_license_group": {"value": "g16users", "details": {"member": True}}
        },
    }
    store.save_interpretation("riverbend", saved)
    loaded_facts, loaded_access = store.load("riverbend")
    assert loaded_facts["programs"]["gaussian"]["license_group"] == "g16users"
    assert loaded_access["gaussian_license"] is True
    saved["answers"]["gaussian_license_group"]["details"] = {"member": False}
    store.save_interpretation("riverbend", saved)
    assert store.load("riverbend")[1]["gaussian_license"] is False


def test_the_cluster_report_shows_the_proposed_level(monkeypatch, tmp_path):
    from inkly.discovery import report

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(report, "resolve_cluster_profile", lambda: None)
    monkeypatch.setattr(store.socket, "getfqdn", lambda: "login1.riverbend.example.edu")
    facts, access = facts_without(monkeypatch, "orca")
    store.save(facts, access, "login1.riverbend.example.edu")
    assert [p["name"] for p in report.cluster_report()["programs"]] == ["gaussian"]
    result, _ = run(facts, Model(*ask_for_orca()), monkeypatch)
    store.save_interpretation("riverbend", confirmed(result))
    levels = {p["name"]: p["level"] for p in report.cluster_report()["programs"]}
    assert levels == {"gaussian": "observed", "orca": "proposed"}


# --- The command line ---------------------------------------------------------------


@pytest.fixture
def saved_cluster(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(store.socket, "getfqdn", lambda: "login1.riverbend.example.edu")
    facts, access = facts_without(monkeypatch, "orca")
    store.save(facts, access, "login1.riverbend.example.edu")
    return facts


def backend_for(model):
    class Backend:
        def max_prompt_length(self):
            return 8000

        def generate(self, prompt, *, stream=True):
            assert stream is False  # a reply meant to be parsed is never streamed
            return model(prompt)

    return Backend(), "test-model"


def test_dry_run_lists_the_lookups_and_loads_no_model(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_load_backend", lambda: pytest.fail("no model"))
    assert cli.main(["interpret", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "module -t spider <word>" in output and "module show <module>" in output
    assert "never runs anything" in output


def test_the_probe_dry_run_does_not_list_the_interpreter_lookups(capsys):
    cli.main(["probe", "--dry-run"])
    assert "<word>" not in capsys.readouterr().out


def test_without_a_saved_check_or_a_model_nothing_happens(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["interpret"]) == 1
    assert "ink cluster probe" in capsys.readouterr().err
    facts, access = facts_without(monkeypatch, "orca")
    monkeypatch.setattr(store.socket, "getfqdn", lambda: "login1.riverbend.example.edu")
    store.save(facts, access, "login1.riverbend.example.edu")
    monkeypatch.setattr(cli, "_load_backend", lambda: None)
    assert cli.main(["interpret"]) == 1
    assert "No language model" in capsys.readouterr().err
    assert not (tmp_path / ".inkly/cluster/riverbend.interpreted.json").exists()


def test_nothing_is_asked_when_nothing_is_open(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(store.socket, "getfqdn", lambda: "login1.riverbend.example.edu")
    facts, access = facts_without(monkeypatch)
    store.save(facts, access, "login1.riverbend.example.edu")
    monkeypatch.setattr(cli, "_load_backend", lambda: pytest.fail("no model"))
    assert cli.main(["interpret"]) == 0
    assert "nothing to ask" in capsys.readouterr().out


def patch_interpret(monkeypatch, model):
    run_shell, _ = shell(monkeypatch)
    real = REAL_RUN
    monkeypatch.setattr(cli, "_load_backend", lambda: backend_for(model))
    monkeypatch.setattr(
        interpret,
        "run",
        lambda facts, generate, **kw: real(
            facts, generate, run_shell=run_shell, **CHECKS, **kw
        ),
    )


def test_a_person_confirms_each_answer_before_it_is_saved(
    monkeypatch, saved_cluster, tmp_path, capsys
):
    patch_interpret(monkeypatch, Model(*ask_for_orca()))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    asked = []
    monkeypatch.setattr(
        cli, "_ask_yes", lambda question: asked.append(question) or True
    )
    assert cli.main(["interpret"]) == 0
    output = capsys.readouterr().out
    assert asked == ["Use this answer?"]
    assert "Suggested: orca/6.0.1" in output and "Evidence:" in output
    assert "Inkly checked: a runnable orca" in output
    path = tmp_path / ".inkly/cluster/riverbend.interpreted.json"
    saved = json.loads(path.read_text())
    assert saved["model"] == "test-model"
    assert saved["answers"]["orca_module"]["value"] == "orca/6.0.1"
    assert "orca: orca/6.0.1 (suggested by the model; you confirmed it)" in (
        cli.summary(*store.load("riverbend"))
    )


def test_declining_or_a_pipe_saves_nothing(
    monkeypatch, saved_cluster, tmp_path, capsys
):
    path = tmp_path / ".inkly/cluster/riverbend.interpreted.json"
    patch_interpret(monkeypatch, Model(*ask_for_orca()))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli, "_ask_yes", lambda question: False)
    assert cli.main(["interpret"]) == 0
    assert not path.exists()
    patch_interpret(monkeypatch, Model(*ask_for_orca()))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert cli.main(["interpret"]) == 0
    assert "Run this in a terminal" in capsys.readouterr().out
    assert not path.exists()


def test_a_model_that_fails_is_reported_and_changes_nothing(
    monkeypatch, saved_cluster, tmp_path, capsys
):
    patch_interpret(monkeypatch, Model(RuntimeError("down")))
    assert cli.main(["interpret"]) == 1
    assert "could not be reached" in capsys.readouterr().err
    assert not (tmp_path / ".inkly/cluster/riverbend.interpreted.json").exists()


def test_json_output_names_what_was_checked(monkeypatch, saved_cluster, capsys):
    patch_interpret(monkeypatch, Model(*ask_for_orca()))
    assert cli.main(["interpret", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok" and data["accepted"][0]["field"] == "orca_module"


# --- The shell allowlist -------------------------------------------------------------


@pytest.mark.parametrize("word", ["-x", "a;b", "", "$(id)", "a b", "x" * 300])
def test_search_words_are_validated_before_any_shell_runs(monkeypatch, word):
    monkeypatch.setattr(environment.shutil, "which", lambda name: pytest.fail("ran"))
    with pytest.raises(ValueError):
        environment.run_login_shell("module_search_lmod", word)


def test_search_scripts_take_exactly_one_word():
    for name in ("module_search_lmod", "module_search_tcl"):
        with pytest.raises(ValueError):
            environment.run_login_shell(name)
    with pytest.raises(ValueError):
        environment.run_login_shell("module_avail", "orca")


def test_the_search_scripts_only_read_and_use_a_positional_word():
    for name in ("module_search_lmod", "module_search_tcl"):
        script = environment.SCRIPTS[name]
        assert '"$1"' in script and "module -t" in script
        assert not any(
            word in script.replace("2>&1", "")
            for word in ("rm ", ">", "sbatch", "eval")
        )


def test_the_tcl_search_is_used_on_clusters_without_lmod(monkeypatch):
    facts, _ = facts_without(monkeypatch, "orca")
    facts["modules"]["system"] = "environment-modules"
    calls = []

    def run_shell(script, argument=None):
        calls.append(script)
        return environment.ShellResult(script, "ok", "orca/6.0.1", script)

    model = Model({"lookup": [{"kind": "search", "word": "orca"}]}, {"proposals": []})
    interpret.run(facts, model, run_shell=run_shell, **CHECKS)
    assert calls == ["module_search_tcl"]


# --- The site's default build ---------------------------------------------------


def test_a_program_answer_is_moved_to_the_site_s_default_build(monkeypatch):
    """The model names an older build; Inkly uses the one the site marks default."""
    facts, _ = facts_without(monkeypatch, "orca")
    model = Model(
        {"lookup": [{"kind": "search", "word": "orca"}]},
        {
            "proposals": [
                {
                    "field": "orca_module",
                    "value": "orca/5.0.4",
                    "evidence": "orca/5.0.4",
                }
            ]
        },
    )
    result, _ = run(facts, model, monkeypatch)
    assert [item["value"] for item in result["accepted"]] == ["orca/6.0.1"]
    assert "defaults to, not orca/5.0.4" in result["accepted"][0]["note"]


@pytest.mark.parametrize(
    "module,names,defaults,expected",
    [
        ("a/1", ["a/1", "a/2", "b/1"], ["a/2"], "a/2"),
        ("a/2", ["a/1", "a/2", "b/1"], ["a/2"], "a/2"),
        ("a/1", ["a/1", "a/2"], [], "a/2"),
        ("a/1", ["a/1", "a/10", "a/9"], [], "a/10"),
        ("a/x/1", ["a/x/1", "a/y/1"], ["a/x/1", "a/y/1"], "a/x/1"),
        ("a/y/1", ["a/x/1", "a/y/1"], ["a/x/1", "a/y/1"], "a/y/1"),
        ("a/1", ["a/1", "b/2"], ["b/2"], "a/1"),
    ],
)
def test_site_default_follows_the_probe_s_choice_of_build(
    module, names, defaults, expected
):
    assert interpret.site_default(module, names, defaults) == expected
