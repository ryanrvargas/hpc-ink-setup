"""Answer a few plain Slurm questions from live data, without the model.

The Slurm plugins already return finished sentences. For the questions below a
language model can only repeat them or get them wrong, so ``ink`` prints the
plugin's own lines. Only a question that matches one of these patterns from its
first word to its last is answered here; anything longer, or about something
else ("why did my job fail?"), still goes to the model.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

_JOB = r"(?:(?:my|the) (?:slurm )?(?:job|jobs)|(?:my )?job \d+(?:_\d+)?)"
_NOW = r"(?: (?:right now|now|at the moment|currently|today|yet))?"
_BE = r"(?:is|are|isn't|aren't|isnt|arent)"

_PATTERNS = (
    (
        "my_jobs",
        "pending",
        (
            rf"why {_BE} {_JOB}(?: (?:still|just|stuck))*"
            rf" (?:pending|waiting|queued|in the queue|not running|not starting"
            rf"|running|starting){_NOW}",
            rf"why (?:hasn't|hasnt|haven't|havent|has|have) {_JOB}(?: not)?"
            rf" started{_NOW}",
        ),
    ),
    (
        "my_jobs",
        "",
        (
            rf"what (?:is|are) {_JOB} doing{_NOW}",
            rf"what (?:is|are) the (?:status|state) of {_JOB}{_NOW}",
            rf"(?:show|list)(?: me)? my (?:current |running |queued |pending )?jobs"
            rf"(?: in the queue)?{_NOW}",
            rf"what jobs do i have(?: running| queued| pending| in the queue)?{_NOW}",
            rf"(?:is|are) {_JOB} (?:running|pending|queued|waiting){_NOW}",
            rf"when (?:will|does|do) {_JOB} (?:start|run|begin)",
            rf"how much time (?:is left|is remaining|do i have left|remains) (?:on|for)"
            rf" (?:my running job|{_JOB})",
        ),
    ),
    (
        "my_recent_jobs",
        "",
        (
            r"how efficient (?:was|were|are|is) my (?:last |recent )?jobs?"
            r"(?: (?:this|last|in the last|over the last|from the last)"
            r"(?: \d{1,2})? (?:week|month|days))?",
        ),
    ),
    (
        "queue_status",
        "idle",
        (
            rf"how many (?:idle|free|available) nodes are there{_NOW}",
            rf"how many nodes are (?:idle|free|available){_NOW}",
            rf"(?:are there any|which) (?:idle|free) nodes{_NOW}",
        ),
    ),
    (
        "node_info",
        "",
        (
            r"what(?: is|'s|s| are) the (?:max|maximum|longest|default)"
            r" (?:walltimes?|wall times?|time limits?|run times?)"
            r"(?: (?:on|for|of) (?:each|every|the|all) partitions?| for a job)?",
            r"what are the partition(?:'s|s)? time limits",
        ),
    ),
)
_COMPILED = tuple(
    (plugin, lead, tuple(re.compile(pattern) for pattern in patterns))
    for plugin, lead, patterns in _PATTERNS
)
_IDLE = re.compile(
    r"^- (?P<name>\S+) \((?P<notes>[^)]*)\): nodes \d+ in use, (\d+) idle"
)


@dataclass(frozen=True)
class FixedQuestion:
    """The plugin that answers a question, and what its first line should say."""

    plugin: str
    lead: str = ""


def match(query: str) -> FixedQuestion | None:
    """The fixed question this is, or None when the model should answer."""
    text = " ".join((query or "").replace("\u2019", "'").casefold().split())
    text = re.sub(r"^(?:hi|hey|hello|please)[, ]+", "", text)
    text = re.sub(r"[\s,]+please$", "", text.rstrip(" ?.!")).rstrip(" ?.!")
    for plugin, lead, patterns in _COMPILED:
        if any(pattern.fullmatch(text) for pattern in patterns):
            return FixedQuestion(plugin, lead)
    return None


def _pending_lead(lines: list[str]) -> str | None:
    if any(
        line.startswith("You have no jobs in the queue")
        or re.match(r"You have \d+ jobs? in the queue: .*\b0 pending", line)
        for line in lines
    ):
        return "None of your jobs is waiting right now."
    return None


def _idle_lead(lines: list[str]) -> str | None:
    counts = []
    for line in lines:
        found = _IDLE.match(line)
        if found and "up" in found["notes"].split(", "):
            counts.append((found["name"], int(found[3])))
    idle = [f"{name} {count}" for name, count in counts if count]
    if idle:
        return f"Idle nodes by partition: {', '.join(idle)}."
    if counts and not any("more partitions" in line for line in lines):
        return "No partition that is up has an idle node right now."
    return None


def answer(question: FixedQuestion, output: str) -> str:
    """The plugin's own lines, with a direct first line where one helps."""
    lines = [line for line in (output or "").splitlines() if line.strip()]
    lines = lines[1:]  # The first line is the title written for the model.
    lead = {"pending": _pending_lead, "idle": _idle_lead}.get(question.lead)
    first = lead(lines) if lead else None
    return "\n".join([first, *lines] if first else lines)
