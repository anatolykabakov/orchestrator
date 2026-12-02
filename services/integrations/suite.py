"""atom_services_suite в sys.path — один раз, одним способом (02.12: было два разных помощника в jira и mattermost)."""

from __future__ import annotations

import pathlib
import sys

SRC = pathlib.Path.home() / "atom" / "atom_services_suite" / "src"


def ensure_on_path() -> None:
    if SRC.is_dir() and str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
