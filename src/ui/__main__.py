"""Module entrypoint launching Streamlit with optional host/port overrides."""

from __future__ import annotations

import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    """Launch ``streamlit run src/ui/app.py`` with optional CLI overrides."""
    from streamlit.web import cli as st_cli

    app_path = str(Path(__file__).with_name("app.py"))
    extra_args = list(argv) if argv is not None else sys.argv[1:]

    # Build a streamlit-compatible argv: streamlit run <app> [--server.port N] [--server.address HOST]
    st_argv = ["streamlit", "run", app_path, *extra_args]
    sys.argv = st_argv
    st_cli.main()


if __name__ == "__main__":
    main()
