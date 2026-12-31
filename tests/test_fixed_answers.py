"""Plain Slurm questions are answered from live data, never by the model."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from inkly import ink_core
from inkly.core import fixed_answers
from inkly.core.runtime import InklyRuntime
from tests.test_runtime_slurm_sources import SINFO, SQUEUE, runtime_with

RUNNING_ONLY = (
    "Your Slurm Jobs (live)\n"
    "You have 1 job in the queue: 1 running, 0 pending.\n"
    "Job names are not included.\n"
    "Running:\n"
    "- 4242 on general: 2 CPUs, 1 node; running for 51 s (2 h limit)\n"
    f"Slurm command: {SQUEUE}"
)
EMPTY = (
    "Your Slurm Jobs (live)\n"
    "You have no jobs in the queue right now. Finished jobs leave the queue; "
    "your recent jobs cover those.\n"
    f"Slurm command: {SQUEUE}"
)
WAITING = (
    "Your Slurm Jobs (live)\n"
    "You have 10 jobs in the queue: 0 running, 10 pending.\n"
    "Pending:\n"
    "- 4243 on general: 2 CPUs, 1 node, 2 h limit; reason Priority; no start "
    "estimate yet\n"
    f"Slurm command: {SQUEUE}"
)


def queue_status(*partitions):
    return "\n".join(["Queue Status", "Partitions:", *partitions])


GENERAL = (
    "- general (default, up): nodes 4 in use, 0 idle, 0 unavailable, 4 total; "
    "CPUs 9 in use, 3 idle, 0 unavailable, 12 total"
)
GPU = (
    "- gpu (up): nodes 1 in use, 1 idle, 0 unavailable, 2 total; "
    "CPUs 9 in use, 3 idle, 0 unavailable, 12 total"
)
DOWN = (
    "- old (down): nodes 0 in use, 3 idle, 0 unavailable, 3 total; "
    "CPUs 0 in use, 3 idle, 0 unavailable, 3 total"
)


@pytest.mark.parametrize(
    ("query", "plugin"),
    [
        ("What are my jobs doing right now?", "my_jobs"),
        ("why is my job pending?", "my_jobs"),
        ("Why isn\u2019t my job running yet?", "my_jobs"),
        ("why is job 123456 still waiting", "my_jobs"),
        ("when will my job start?", "my_jobs"),
        ("When will job 123456 start?", "my_jobs"),
        ("is my job running yet?", "my_jobs"),
        ("How much time is left on my running job?", "my_jobs"),
        ("please show my queued jobs", "my_jobs"),
        ("how efficient were my jobs this week?", "my_recent_jobs"),
        ("how efficient were my jobs in the last 14 days", "my_recent_jobs"),
        ("How many idle nodes are there?", "queue_status"),
        ("What is the maximum walltime on each partition?", "node_info"),
        ("what is the maximum time limit for a job?", "node_info"),
    ],
)
def test_plain_slurm_questions_have_a_fixed_answer(query, plugin):
    assert fixed_answers.match(query).plugin == plugin


@pytest.mark.parametrize(
    "query",
    [
        "",
        "why did my job fail?",
        "why was my job cancelled?",
        "why is my job pending and should I use another partition?",
        "why is my job running out of memory?",
        "why is my job running slowly?",
        "how do I show my jobs in Python?",
        "why are other people's jobs pending?",
        "why is the job market so slow?",
        "when will my job start writing output?",
        "how efficient were my jobs compared with Gaussian's advice?",
        "how many idle nodes do I need for this job?",
        "what is 2+2",
    ],
)
def test_anything_else_still_goes_to_the_model(query):
    assert fixed_answers.match(query) is None


@pytest.mark.parametrize("output", [RUNNING_ONLY, EMPTY])
def test_no_pending_job_is_never_called_pending(monkeypatch, output):
    runtime, conversation, backend = runtime_with(monkeypatch, {"my_jobs": output})

    response = runtime.handle_query("user1", "why is my job pending?")

    assert backend.prompts == []
    assert response.startswith("None of your jobs is waiting right now.\n")
    assert response.endswith(f"From these read-only Slurm commands:\n  {SQUEUE}")
    assert "Your Slurm Jobs (live)" not in response
    said = conversation.appended[-1]
    assert said[:2] == ("user1", "assistant")
    assert said[2] == InklyRuntime.split_source_note(response)[0]


def test_ten_pending_jobs_are_not_read_as_none(monkeypatch):
    runtime, _, backend = runtime_with(monkeypatch, {"my_jobs": WAITING})

    response = runtime.handle_query("user1", "why is my job pending?")

    assert "None of your jobs" not in response
    assert "reason Priority" in response and backend.prompts == []


@pytest.mark.parametrize(
    ("partitions", "first"),
    [
        ((GENERAL, GPU), "Idle nodes by partition: gpu 1."),
        ((GENERAL, DOWN), "No partition that is up has an idle node right now."),
        # The rest of a long list may have some, so nothing is claimed.
        ((GENERAL, "- and 3 more partitions"), "Partitions:"),
    ],
)
def test_idle_nodes_are_counted_from_the_partitions(partitions, first):
    question = fixed_answers.match("how many idle nodes are there?")

    text = fixed_answers.answer(question, queue_status(*partitions))

    assert text.splitlines()[0] == first


def test_a_failed_plugin_or_other_question_uses_the_model(monkeypatch):
    def broken(_query):
        raise RuntimeError("no scheduler")

    runtime, _, backend = runtime_with(monkeypatch, {"my_jobs": RUNNING_ONLY})
    assert runtime.handle_query("user1", "why did my job fail?")
    assert len(backend.prompts) == 1 and not runtime.answered_without_model

    runtime.plugins.discover()["my_jobs"].run = broken
    runtime.handle_query("user1", "why is my job pending?")
    assert len(backend.prompts) == 2


def test_a_terminal_prints_an_answer_the_model_did_not_stream(monkeypatch, capsys):
    class FixedRuntime:
        CLUSTER_SCOPE_WITHHELD_RESPONSE = "withheld"
        answered_without_model = True

        def __init__(self, cfg):
            pass

        def handle_query(self, user_id, query):
            return f"1 running\n\n{InklyRuntime.SOURCE_NOTE_HEADER}\n  {SINFO}"

    monkeypatch.setattr(ink_core, "_load_config", lambda: SimpleNamespace())
    monkeypatch.setattr(ink_core, "InklyRuntime", FixedRuntime)
    monkeypatch.setattr(ink_core.sys, "argv", ["ink", "my", "jobs"])
    monkeypatch.setattr(ink_core.sys.stdout, "isatty", lambda: True)

    assert ink_core.main() == 0
    printed = capsys.readouterr().out
    assert printed.count("1 running") == 1 and printed.count(SINFO) == 1
