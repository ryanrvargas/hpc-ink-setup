"""An optional language model that fills gaps the probe could not.

The probe (``inkly.discovery.probe``) is the foundation and never needs a model.
This layer runs afterwards, only for questions the probe left open, such as
"which module provides ORCA?" on a cluster whose modules are named unusually.

The model gets a short summary and the list of open questions. It may ask for a
few read-only module lookups (a search by one word, or ``module show`` for a
module the cluster lists). It then proposes answers, each with a line copied
from a lookup result as evidence. Nothing it says is trusted:

- a proposal must answer a question that is still open (the probe's own
  findings are never overridden);
- its evidence line must appear in what the model was shown, and must contain
  the proposed value;
- the value must pass a check made by Inkly itself (the module exists and
  provides the program, the group exists, and so on);
- the person confirms each proposal before it is saved;
- a saved answer is marked ``proposed`` and is dropped when the cluster's
  fingerprint changes.

The model never runs a command: Inkly runs the fixed lookups it asks for.
"""

from __future__ import annotations

import grp
import json
import os
import re

from inkly.discovery import environment, parsers
from inkly.discovery import probe as probe_module


SCHEMA_VERSION = 1
MAX_LOOKUPS = 10
MAX_ROUNDS = 4
MAX_PROPOSALS = 8
LOOKUP_TEXT_CHARS = 1500
SEARCH_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{1,39}")
GROUP_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,31}")
EVIDENCE_CHARS = (8, 300)

# The open questions, in the words the model sees.
QUESTIONS = {
    "gaussian_module": "Which module provides Gaussian (g16)? Give its full name.",
    "orca_module": "Which module provides ORCA? Give its full name.",
    "orca_needs": "Which MPI module must be loaded for ORCA? Give its full name.",
    "gaussian_license_group": (
        "Which Unix group may use Gaussian here? Give only the group's name."
    ),
}
# Questions that are answered with a module the cluster lists.
MODULE_FIELDS = ("gaussian_module", "orca_module", "orca_needs")
PROGRAM_OF = {"gaussian_module": "gaussian", "orca_module": "orca"}
# Words that make a line of 'module show' worth keeping when text is cut.
KEEP = re.compile(
    r"whatis|help|setenv|prepend_path|depends_on|prereq|load|group|licen|restrict",
    re.I,
)
# Words that make a module name worth listing in the summary.
HINTS = re.compile(r"gauss|g16|g09|orca|mpi|chem|quantum", re.I)

INSTRUCTIONS = """\
You help Inkly understand the software modules of one Slurm cluster.
Reply with ONE JSON object and nothing else.

Only the open questions below need answers. Use module names that appear in the
lookup results; never invent one. To look something up, reply with
{"lookup": [{"kind": "search", "word": "gauss"}, {"kind": "show", "module": "name/version"}]}
("search" lists modules matching one word; "show" shows one listed module).
When you know enough, reply with
{"proposals": [{"field": "<question id>", "value": "<answer>", "evidence": "<one line copied exactly from a lookup result>"}]}
Leave out any question you cannot answer from the results. {"proposals": []} is a good answer when unsure."""


def _now() -> str:
    return probe_module._now()


def _squash(text: str) -> str:
    return " ".join(str(text).split())


# --- What is still unknown ------------------------------------------------------


def find_unknowns(facts: dict) -> list[str]:
    """The ids of questions the probe left open, from the saved cluster facts."""
    if not (facts or {}).get("scheduler", {}).get("supported"):
        return []
    modules = facts.get("modules") or {}
    if not modules.get("system") or not modules.get("names"):
        return []
    programs = facts.get("programs") or {}
    unknown = []
    for name in ("gaussian", "orca"):
        if name not in programs:
            unknown.append(f"{name}_module")
    orca = programs.get("orca")
    if orca and not orca.get("needs"):
        unknown.append("orca_needs")
    gaussian = programs.get("gaussian")
    if (
        gaussian
        and not gaussian.get("install_dir")
        and not gaussian.get("license_group")
    ):
        unknown.append("gaussian_license_group")
    return unknown


# --- Reading the model's reply --------------------------------------------------


def parse_reply(text: str):
    """The first JSON object in a reply, or None. Models often add prose."""
    text = text or ""
    for start in (match.start() for match in re.finditer(r"\{", text)):
        depth, in_string, escaped = 0, False, False
        for end in range(start, len(text)):
            char = text[end]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(text[start : end + 1])
                    except ValueError:
                        break
                    if isinstance(value, dict):
                        return value
                    break
    return None


# --- The prompt -----------------------------------------------------------------


def _condense(text: str, limit: int = LOOKUP_TEXT_CHARS) -> str:
    """Cut lookup output to ``limit`` characters, keeping the useful lines."""
    lines = [line.rstrip() for line in (text or "").splitlines() if line.strip()]
    if sum(len(line) + 1 for line in lines) <= limit:
        return "\n".join(lines)
    chosen, used = set(), 0
    order = [i for i, line in enumerate(lines) if KEEP.search(line)]
    order += [i for i in range(len(lines)) if i not in set(order)]
    for index in order:
        cost = len(lines[index]) + 1
        if used + cost > limit:
            continue
        chosen.add(index)
        used += cost
    return "\n".join(lines[i] for i in sorted(chosen))


def _summary(facts: dict) -> str:
    modules = facts.get("modules") or {}
    names = modules.get("names") or []
    bases = sorted({name.split("/", 1)[0] for name in names})
    related = [base for base in bases if HINTS.search(base)][:40]
    lines = [
        f"Module system: {modules.get('system')}, {len(names)} modules "
        f"({len(bases)} names).",
    ]
    if related:
        lines.append("Names that may matter: " + ", ".join(related))
    found = sorted((facts.get("programs") or {}))
    if found:
        lines.append("Programs the probe already found: " + ", ".join(found))
    return "\n".join(lines)


def build_prompt(facts, unknowns, transcript, lookups_left, limit) -> str:
    """The text sent to the model, cut to fit ``limit`` characters."""
    head = [INSTRUCTIONS, "", "Open questions:"]
    head += [f"- {field}: {QUESTIONS[field]}" for field in unknowns]
    head += ["", _summary(facts)]
    if lookups_left > 0:
        tail = f"You may ask for up to {lookups_left} more lookups."
    else:
        tail = "No more lookups are allowed: reply with proposals now."
    tail = "\n" + tail + " Reply with one JSON object only."

    def render(entries):
        out = []
        for entry in entries:
            out.append(f"\nLookup {entry['label']}:\n{entry['text']}")
        return "".join(out)

    entries = [dict(entry) for entry in transcript]
    prefix = "\n".join(head)
    while True:
        prompt = prefix + render(entries) + tail
        if len(prompt) <= limit or not entries:
            break
        # Cut the largest result in half; drop the oldest once they are small.
        biggest = max(entries, key=lambda entry: len(entry["text"]))
        if len(biggest["text"]) > 200:
            biggest["text"] = _condense(biggest["text"], len(biggest["text"]) // 2)
        else:
            entries.pop(0)
    return prompt[:limit]


# --- Lookups --------------------------------------------------------------------


def _resolve_module(value, names, defaults):
    """An exact module name from a name or a bare program name, or None."""
    if not isinstance(value, str) or not environment.MODULE_ARGUMENT.fullmatch(value):
        return None
    if value in names:
        return value
    versions = [name for name in names if name.split("/", 1)[0] == value]
    if not versions:
        return None
    marked = [name for name in versions if name in defaults]
    return marked[0] if marked else sorted(versions, key=environment._natural)[-1]


def site_default(module, names, defaults):
    """The build of ``module``'s program that the probe would choose.

    A program often has several builds, and a model tends to name the first one
    listed. The probe uses the build the site marks as default, or the highest
    version when none is marked, so a program answer is moved to that one too.
    A build the site itself marks as a default is kept.
    """
    family = [
        name for name in names if name.split("/", 1)[0] == module.split("/", 1)[0]
    ]
    marked = [name for name in family if name in defaults]
    if module in marked:
        return module
    if marked:
        return marked[0]
    return sorted(family, key=environment._natural)[-1] if family else module


class _Session:
    """Runs the fixed lookups for one interpretation and remembers what was shown."""

    def __init__(self, facts, run_shell):
        modules = facts.get("modules") or {}
        self.names = modules.get("names") or []
        self.defaults = modules.get("defaults") or []
        self.system = modules.get("system")
        self.run_shell = run_shell
        self.transcript = []  # what the model was shown
        self.shows = {}  # module -> parsed 'module show'
        self.log = []  # {"kind", "target", "ok", "by"}

    def seen(self) -> str:
        return _squash(" ".join(entry["text"] for entry in self.transcript))

    def line_with(self, module):
        """The first line of a lookup result that names ``module``, or None."""
        pattern = re.compile(
            r"(?<![A-Za-z0-9._+/-])" + re.escape(module) + r"(?![A-Za-z0-9._+-])"
        )
        for entry in self.transcript:
            for line in str(entry["text"]).splitlines():
                if pattern.search(line):
                    return _squash(line)[: EVIDENCE_CHARS[1]]
        for entry in self.transcript:
            if entry["label"] == f"show {module}":
                first = next(iter(str(entry["text"]).splitlines()), "")
                return _squash(f"module show {module}: {first}")[: EVIDENCE_CHARS[1]]
        return None

    def show(self, module, by):
        """Run 'module show' once per module; return the parsed result or None."""
        if module in self.shows:
            return self.shows[module]
        result = self.run_shell("module_show", module)
        self.log.append({"kind": "show", "target": module, "ok": result.ok, "by": by})
        parsed = (
            {"ok": True, **parsers.module_show(result.output), "text": result.output}
            if result.ok
            else {"ok": False, "text": ""}
        )
        self.shows[module] = parsed
        return parsed

    def lookup(self, request):
        """Run one lookup the model asked for. Returns (ok, message)."""
        if not isinstance(request, dict):
            return False, "not an object"
        kind = request.get("kind")
        if kind == "search":
            word = request.get("word")
            if not isinstance(word, str) or not SEARCH_WORD.fullmatch(word):
                return False, "a search word is letters, digits and . _ + - only"
            script = (
                "module_search_lmod" if self.system == "lmod" else "module_search_tcl"
            )
            result = self.run_shell(script, word)
            self.log.append(
                {"kind": "search", "target": word, "ok": result.ok, "by": "model"}
            )
            text = _condense(result.output) if result.ok else "(the search failed)"
            self.transcript.append({"label": f"search {word}", "text": text})
            return True, ""
        if kind == "show":
            module = _resolve_module(request.get("module"), self.names, self.defaults)
            if module is None:
                return False, "that module is not on the cluster's list"
            parsed = self.show(module, "model")
            text = _condense(parsed["text"]) if parsed["ok"] else "(show failed)"
            self.transcript.append({"label": f"show {module}", "text": text})
            return True, ""
        return False, "kind must be search or show"


# --- Checking a proposal --------------------------------------------------------


def _check_module_proposal(field, module, session, stat, isfile, executable, identity):
    """Check a module answer with Inkly's own look at the module. (ok, why, details)"""
    shown = session.show(module, "check")
    if not shown["ok"]:
        return False, "'module show' failed for it", None
    if field == "gaussian_module":
        install = environment.gaussian_install(shown, stat=stat)
        if not install:
            return False, "its install folder could not be found", None
        if install["install_dir"].rstrip("/").rsplit("/", 1)[-1] not in ("g16", "g09"):
            return False, "its install folder is not a Gaussian one", None
        if install["scratch"]:
            install["scratch"] = environment.template(install["scratch"], *identity)
        return (
            True,
            f"its install folder {install['install_dir']} exists",
            {"install": install, "needs": shown.get("needs", [])},
        )
    if field == "orca_module":
        for path in shown.get("paths", []):
            binary = os.path.join(path, "orca")
            if isfile(binary) and executable(binary):
                return (
                    True,
                    f"a runnable orca is in {path}",
                    {"needs": shown.get("needs", [])},
                )
        return False, "no runnable orca was found on its PATH", None
    return False, "unexpected field", None


def check_proposal(
    proposal,
    unknowns,
    facts,
    session,
    *,
    stat=os.stat,
    isfile=os.path.isfile,
    executable=lambda path: os.access(path, os.X_OK),
    group_exists=None,
    my_groups=None,
    identity=None,
) -> dict:
    """Decide whether one proposal is acceptable. Returns an accepted/rejected record."""
    if group_exists is None:

        def group_exists(name):
            try:
                grp.getgrnam(name)
            except KeyError:
                return False
            return True

    identity = identity or probe_module._identity()
    field = proposal.get("field") if isinstance(proposal, dict) else None
    value = proposal.get("value") if isinstance(proposal, dict) else None
    evidence = proposal.get("evidence") if isinstance(proposal, dict) else None
    record = {"field": field, "value": value, "evidence": evidence}

    def reject(reason):
        return {**record, "ok": False, "reason": reason}

    if field not in unknowns:
        return reject("that question is not open")
    if not isinstance(value, str) or not value.strip():
        return reject("no answer given")
    names, defaults = session.names, session.defaults
    module_answer = None
    if field in MODULE_FIELDS:
        module_answer = _resolve_module(value.strip(), names, defaults)
        if module_answer is None:
            return reject("that module is not on the cluster's list")
    quote = _squash(evidence) if isinstance(evidence, str) else ""
    quoted_ok = (
        EVIDENCE_CHARS[0] <= len(quote) <= EVIDENCE_CHARS[1] and quote in session.seen()
    )
    if module_answer is not None:
        # The quote is for the person reading the answer. What Inkly relies on is
        # that the module showed up in a lookup result, so when the model quotes a
        # heading instead of the module's line, Inkly uses the line itself.
        mentions = module_answer.split("/", 1)[0].lower() in quote.lower()
        if not (quoted_ok and mentions):
            line = session.line_with(module_answer)
            if line is None:
                return reject("the module did not appear in any lookup result")
            quote = line
            record["evidence"] = line
    else:
        if not isinstance(evidence, str):
            return reject("no evidence")
        if not EVIDENCE_CHARS[0] <= len(quote) <= EVIDENCE_CHARS[1]:
            return reject("the evidence is the wrong length")
        if quote not in session.seen():
            return reject("the evidence was not in the lookup results")

    if field in MODULE_FIELDS:
        module = module_answer
        if field in PROGRAM_OF:
            module = site_default(module, names, defaults)
        record["value"] = module
        if field == "orca_needs":
            mpi = environment.find_programs(names, defaults).get("openmpi")
            if not mpi or module not in mpi["modules"]:
                return reject("it is not an MPI module")
            return {
                **record,
                "ok": True,
                "note": "the cluster lists it as an MPI module",
                "details": {},
            }
        ok, why, details = _check_module_proposal(
            field, module, session, stat, isfile, executable, identity
        )
        if not ok:
            return reject(why)
        if module != module_answer:
            why = f"the build the site defaults to, not {module_answer}; {why}"
        return {**record, "ok": True, "note": why, "details": details}

    # gaussian_license_group
    group = value.strip()
    if not GROUP_NAME.fullmatch(group):
        return reject("not a valid group name")
    if group.lower() not in quote.lower():
        return reject("the evidence does not mention the group")
    if not group_exists(group):
        return reject("no such group on this system")
    mine = environment.user_groups() if my_groups is None else my_groups
    return {
        **record,
        "ok": True,
        "note": "the group exists here"
        + (
            " and you belong to it" if group in mine else " and you do not belong to it"
        ),
        "details": {"member": group in mine},
    }


# --- The whole run --------------------------------------------------------------


def run(
    facts: dict,
    generate,
    *,
    run_shell=environment.run_login_shell,
    max_prompt: int = 8000,
    now=_now,
    **checks,
) -> dict:
    """Ask the model about the open questions and check what it proposes.

    ``generate`` takes a prompt and returns text. Returns a record with the
    ``unknowns``, the ``accepted`` and ``rejected`` proposals, every lookup
    run, and a ``status``.
    """
    unknowns = find_unknowns(facts)
    record = {
        "schema_version": SCHEMA_VERSION,
        "cluster": facts.get("cluster"),
        "fingerprint": facts.get("fingerprint"),
        "interpreted_at": now(),
        "unknowns": unknowns,
        "accepted": [],
        "rejected": [],
        "lookups": [],
        "status": "nothing_to_ask" if not unknowns else "ok",
    }
    if not unknowns:
        return record
    session = _Session(facts, run_shell)
    lookups_left = MAX_LOOKUPS
    proposals = None
    for _round in range(MAX_ROUNDS):
        prompt = build_prompt(
            facts, unknowns, session.transcript, lookups_left, max_prompt
        )
        try:
            reply = generate(prompt)
        except Exception as exc:  # the model may be missing or unreachable
            record["status"] = "model_failed"
            record["error"] = str(exc)[:200]
            break
        data = parse_reply(reply)
        if data is None:
            record["status"] = "unreadable_reply"
            break
        if isinstance(data.get("proposals"), list):
            proposals = data["proposals"][:MAX_PROPOSALS]
            break
        requests = data.get("lookup")
        if not isinstance(requests, list) or not requests or lookups_left <= 0:
            record["status"] = "no_answer"
            break
        for request in requests[:lookups_left]:
            ok, why = session.lookup(request)
            lookups_left -= 1
            if not ok:
                session.transcript.append(
                    {"label": "refused", "text": f"The lookup was refused: {why}."}
                )
    else:
        # Out of rounds with lookups only: one last chance to answer.
        prompt = build_prompt(facts, unknowns, session.transcript, 0, max_prompt)
        try:
            data = parse_reply(generate(prompt))
        except Exception as exc:
            data = None
            record["status"] = "model_failed"
            record["error"] = str(exc)[:200]
        if data and isinstance(data.get("proposals"), list):
            proposals = data["proposals"][:MAX_PROPOSALS]
    for proposal in proposals or []:
        result = check_proposal(proposal, unknowns, facts, session, **checks)
        if result["ok"]:
            record["accepted"].append(
                {
                    key: result[key]
                    for key in ("field", "value", "evidence", "note", "details")
                }
            )
        else:
            record["rejected"].append(
                {
                    key: result.get(key)
                    for key in ("field", "value", "evidence", "reason")
                }
            )
    # One answer per question: keep the first accepted.
    seen_fields, unique = set(), []
    for item in record["accepted"]:
        if item["field"] not in seen_fields:
            seen_fields.add(item["field"])
            unique.append(item)
    record["accepted"] = unique
    record["lookups"] = session.log
    return record


# --- Saved answers --------------------------------------------------------------


def apply_answers(facts: dict, saved: dict | None) -> dict:
    """Facts with confirmed answers filled into gaps; the probe's findings win.

    Answers are used only when they were saved for the same fingerprint, and
    only for questions that are still open.
    """
    if not saved or not facts or saved.get("fingerprint") != facts.get("fingerprint"):
        return facts
    answers = saved.get("answers") or {}
    open_questions = set(find_unknowns(facts))
    merged = json.loads(json.dumps(facts))
    programs = merged.setdefault("programs", {})
    for field in ("gaussian_module", "orca_module"):
        answer = answers.get(field)
        if field not in open_questions or not isinstance(answer, dict):
            continue
        details = answer.get("details") or {}
        program = {
            "modules": [answer["value"]],
            "default": answer["value"],
            "default_marked": False,
            "source": "interpreter",
            "level": "proposed",
            "needs": list(details.get("needs") or []),
        }
        program.update(details.get("install") or {})
        programs[PROGRAM_OF[field]] = program
    answer = answers.get("orca_needs")
    orca = programs.get("orca")
    if orca and not orca.get("needs") and isinstance(answer, dict):
        orca["needs"] = [answer["value"]]
        orca.setdefault("source", "interpreter")
    answer = answers.get("gaussian_license_group")
    gaussian = programs.get("gaussian")
    if (
        answer
        and gaussian
        and not gaussian.get("install_dir")
        and not gaussian.get("license_group")
    ):
        gaussian["license_group"] = answer["value"]
        gaussian.setdefault("source", "interpreter")
        gaussian.setdefault("level", "proposed")
    return merged


def saved_record(result: dict, confirmed: list[dict], model: str, now=_now) -> dict:
    """What is stored after the person confirms some of the accepted answers."""
    return {
        "schema_version": SCHEMA_VERSION,
        "cluster": result["cluster"],
        "fingerprint": result["fingerprint"],
        "confirmed_at": now(),
        "model": model,
        "answers": {
            item["field"]: {
                "value": item["value"],
                "evidence": item["evidence"],
                "details": item.get("details") or {},
            }
            for item in confirmed
        },
    }


def dry_run_text() -> list[str]:
    """What the interpreter may run, as people would type it."""
    return [
        environment.SHOWN["module_search_lmod"],
        environment.SHOWN["module_search_tcl"],
        environment.SHOWN["module_show"],
    ]
