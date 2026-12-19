"""Fill a data folder with a realistic, fully synthetic workspace for the UI and screenshots.

Usage: python scripts/seed_demo.py HOME   (same as: agentfoundry --home HOME seed)
Prints a summary line, then the document run id and the quiet triage run id on the last two lines.
"""

from __future__ import annotations

import sys

from agentfoundry.seed import seed


def main(home: str) -> None:
    ids = seed(home)
    print(f"seeded {home}: " + ", ".join(f"{k} {v}" for k, v in ids.items()))
    print(ids["document"])
    print(ids["quiet"])


if __name__ == "__main__":
    main(sys.argv[1])
