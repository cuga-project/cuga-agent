"""Checks the files of an environment and says what is wrong with them.

    python -m cuga.backend.computer_use.check FOLDER [FOLDER ...]

Prints one line for every problem, with the file and the place, and ends with
1 when there is any. A folder with no problem gets one line that says what it
holds.
"""

from __future__ import annotations

import sys
from typing import List, Optional

from . import files


def main(arguments: Optional[List[str]] = None) -> int:
    folders = sys.argv[1:] if arguments is None else arguments
    if not folders:
        print(__doc__.strip())
        return 2
    wrong = 0
    for where in folders:
        problems = files.check(where)
        wrong += len(problems)
        for problem in problems:
            print(f"{where}: {problem}")
        if not problems:
            loaded = files.load(where)
            holds = [(len(loaded.profile.states), "state"), (len(loaded.procedures), "procedure")]
            counted = ", ".join(f"{number} {thing}{'' if number == 1 else 's'}" for number, thing in holds)
            print(f"{where}: ok. {loaded.name}, kind {loaded.site.kind}, {counted}")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
