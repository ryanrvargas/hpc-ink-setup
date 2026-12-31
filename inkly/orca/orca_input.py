"""Read and set the resources in an ORCA input.

ORCA takes its process count from ``%pal nprocs N end`` or a ``PALN`` keyword
and its memory from ``%maxcore`` (MB for each process). Slurm has to be asked
for the same amounts, so Inkly reads them from the input and, when the person
chooses other values, writes them into the copy that runs. The person's own
file is never changed.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

# ORCA's own default when an input has no %maxcore, in MB for each process.
DEFAULT_MAXCORE_MB = 4096

_NEW_JOB = re.compile(r"(?im)^[ \t]*\$new_job\b.*$")
_PAL_BLOCK = re.compile(r"(?is)%pal\b(?P<body>.*?)\bend\b")
_NPROCS = re.compile(r"(?i)\bnprocs\b\s*=?\s*(?P<count>\d+)")
_PAL_GROUP = re.compile(r"(?i)\bnprocs_group\b")
_SIMPLE_LINE = re.compile(r"(?m)^[ \t]*!.*$")
_PAL_WORD = re.compile(r"(?i)(?<![\w-])PAL(?P<count>\d+)(?:\(\d+x\d+\))?(?![\w-])")
_MAXCORE = re.compile(r"(?i)%maxcore\s*=?\s*(?P<count>\d+)")
_COORDINATES = re.compile(r"(?im)^[ \t]*(?:\*|%coords\b)")
# Only the input file is sent to the cluster, so it has to hold everything.
_OTHER_FILES = (
    re.compile(r"(?im)^[ \t]*\*[ \t]*(?:xyz|gzmt|int|pdb)file\b"),
    re.compile(r"(?i)%(?:moinp|pointcharges|compound|include)\b"),
    re.compile(r"(?i)\b(?:inhessname|gbwname|neb_\w*file)\b"),
)
_FILE_NAME = re.compile(
    r'"[^"\n]*\.(?:xyz|allxyz|gbw|hess|pc|cmp|inp|pdb|prms|bas|loc|uno|nto)"', re.I
)
_BASE = re.compile(r"(?i)%base\b")


@dataclass(frozen=True)
class OrcaRequest:
    """What an input asks for; None where it doesn't say or its steps differ."""

    steps: int
    processes: int | None
    maxcore_mb: int | None
    # Whether %pal also divides the processes into groups.
    grouped: bool = False


def _blank(match):
    return re.sub(r"[^\n]", " ", match[0])


def _without_comments(text: str) -> str:
    """The same text with comments blanked, so positions still line up.

    A comment runs from # to the end of the line or to the next #.
    """
    return re.sub(r"#[^#\n]*#?", _blank, text)


def _sections(text: str):
    """(start, end) of each step; steps are separated by $new_job lines."""
    starts = [0] + [match.end() for match in _NEW_JOB.finditer(_without_comments(text))]
    ends = [match.start() for match in _NEW_JOB.finditer(_without_comments(text))]
    return list(zip(starts, ends + [len(text)]))


def _process_marks(section: str):
    """Matches of every process count in one comment-free step."""
    marks = []
    for block in _PAL_BLOCK.finditer(section):
        for found in _NPROCS.finditer(section, block.start("body"), block.end("body")):
            marks.append(found)
    words = []
    for line in _SIMPLE_LINE.finditer(section):
        words += _PAL_WORD.finditer(section, line.start(), line.end())
    return marks, words


def _agreed(values):
    return values[0] if values and len(set(values)) == 1 else None


def decode(data: bytes) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("The ORCA input must be UTF-8 text") from None
    if "\x00" in text:
        raise ValueError("The ORCA input must be a text file without NUL bytes")
    return text.replace("\r\n", "\n")


def read(data: bytes) -> OrcaRequest:
    """Check a self-contained ORCA input and read what it asks for."""
    text = _without_comments(decode(data))
    if any(pattern.search(text) for pattern in _OTHER_FILES) or _FILE_NAME.search(text):
        raise ValueError(
            "This ORCA input reads another file, which Inkly does not send. Put "
            "the coordinates and settings in the input itself"
        )
    if _BASE.search(text):
        raise ValueError(
            "This ORCA input sets %base, so Inkly could not find its results. "
            "Remove that line; results are named after the input file"
        )
    processes, memory, grouped = [], [], False
    sections = _sections(text)
    for start, end in sections:
        section = text[start:end]
        if not _SIMPLE_LINE.search(section) and "%" not in section:
            raise ValueError("Every ORCA step needs a keyword line starting with !")
        marks, words = _process_marks(section)
        counts = [int(mark["count"]) for mark in marks + words]
        if len(set(counts)) > 1:
            raise ValueError(
                "This ORCA input gives two different process counts; keep one %pal "
                "or PAL setting"
            )
        processes.append(counts[0] if counts else 1)
        limits = [int(match["count"]) for match in _MAXCORE.finditer(section)]
        memory.append(_agreed(limits) if limits else DEFAULT_MAXCORE_MB)
        grouped = grouped or any(
            _PAL_GROUP.search(block["body"]) for block in _PAL_BLOCK.finditer(section)
        )
    if not _COORDINATES.search(text):
        raise ValueError("This ORCA input has no coordinates")
    if 0 in processes or 0 in memory:
        raise ValueError("ORCA processes and %maxcore must be at least 1")
    return OrcaRequest(
        steps=len(sections),
        processes=_agreed(processes),
        maxcore_mb=None if None in memory else _agreed(memory),
        grouped=grouped,
    )


def with_resources(data: bytes, processes: int, maxcore_mb: int) -> bytes:
    """The input to run: the same calculation with these resources in each step."""
    text = decode(data)
    plain = _without_comments(text)
    edits = []  # (start, end, replacement), positions in ``text``
    for start, end in _sections(text):
        section = plain[start:end]
        marks, words = _process_marks(section)
        for mark in marks:
            edits.append(
                (start + mark.start("count"), start + mark.end("count"), str(processes))
            )
        for word in words:
            edits.append((start + word.start(), start + word.end(), ""))
        limits = list(_MAXCORE.finditer(section))
        for limit in limits:
            edits.append(
                (
                    start + limit.start("count"),
                    start + limit.end("count"),
                    str(maxcore_mb),
                )
            )
        added = "" if limits else f"%maxcore {maxcore_mb}\n"
        if not marks and processes > 1:
            added += f"%pal nprocs {processes} end\n"
        if added:
            # After a $new_job line the step starts with that line's own newline.
            edits.append((start, start, ("\n" if start else "") + added))
    for begin, finish, replacement in sorted(edits, reverse=True):
        text = text[:begin] + replacement + text[finish:]
    return text.encode("utf-8")
