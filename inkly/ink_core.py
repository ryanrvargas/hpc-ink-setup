from __future__ import annotations

import os
import sys
from pathlib import Path

from inkly.config import TomlParser
from inkly.core.runtime import InklyRuntime


# Default Inkly home directory.
# This is where config and other runtime data are expected to live.
DEFAULT_INKLY_HOME = Path.home() / ".inkly"

# Path to the main configuration file.
CONFIG_PATH = DEFAULT_INKLY_HOME / "config.toml"


def _load_config():
    """
    Load the Inkly configuration from the TOML file.

    This uses the TomlParser abstraction so config parsing logic
    stays centralized and consistent across the project.
    """
    parser = TomlParser(CONFIG_PATH)
    return parser.load()


def _build_user_id() -> str:
    """
    Build a user identifier for conversation tracking.

    Uses the USER environment variable when available.
    Falls back to "default" if not set.
    """
    return os.environ.get("USER") or os.environ.get("LOGNAME") or "default"


def _build_query(argv: list[str]) -> str:
    """
    Build the query string from CLI arguments.

    All arguments after the command are joined into a single string.
    Leading and trailing whitespace is removed.
    """
    return " ".join(argv).strip()


def _response_was_streamed(runtime: InklyRuntime, response: str) -> bool:
    """Return whether the response was already streamed by the model backend."""
    if getattr(runtime, "answered_without_model", False):
        return False
    return response != runtime.CLUSTER_SCOPE_WITHHELD_RESPONSE


def main() -> int:
    """
    Main CLI entry point.

    Flow:
    - read CLI arguments and build query string
    - load configuration
    - initialize runtime
    - execute the query
    - render or finalize the response for the terminal

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    if sys.argv[1:] == ["tensor"]:
        from inkly.gaussian.tensor import main as tensor_main

        return tensor_main()
    if sys.argv[1:] == ["tensor", "--session"]:
        from inkly.gaussian.tensor import main as tensor_main

        return tensor_main(session=True)
    if sys.argv[1:2] == ["cluster"]:
        # Cluster discovery. Only `interpret` may load the language model.
        from inkly.discovery.cli import main as cluster_main

        return cluster_main(sys.argv[2:])

    # Build query from command-line arguments.
    query = _build_query(sys.argv[1:])

    # Require a non-empty query.
    if not query:
        print("Usage: ink <prompt>", file=sys.stderr)
        return 1

    try:
        # Load configuration from disk.
        cfg = _load_config()
    except Exception as exc:
        # Fail early if config cannot be loaded or parsed.
        print(f"Inkly config error: {exc}", file=sys.stderr)
        return 1

    try:
        # Initialize runtime and process the query.
        runtime = InklyRuntime(cfg)
        user_id = _build_user_id()
        response = runtime.handle_query(user_id, query)

        # Model-backed responses stream directly in an interactive terminal.
        # Deterministic runtime responses do not, so render those explicitly.
        if not sys.stdout.isatty() or not _response_was_streamed(runtime, response):
            print(response)
        else:
            # The model's answer is already on screen; the list of Slurm
            # commands behind it is added by the runtime and printed here.
            answer, source_note = runtime.split_source_note(response)
            if answer and not answer.endswith("\n"):
                print()
            if source_note:
                print()
                print(source_note)

        return 0
    except Exception as exc:
        # Catch runtime-level failures and report them cleanly.
        print(f"Inkly runtime error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # Run main() and exit with its return code.
    raise SystemExit(main())
