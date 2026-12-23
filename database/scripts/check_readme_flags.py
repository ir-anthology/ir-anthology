#!/usr/bin/env python3
"""Fail if README.md's server flag table disagrees with manager/qlever.py.

That table has drifted twice already (it exists because of a code-review finding
that it had diverged in the first place), and the drift is invisible: the server
runs fine on the real flags while the docs describe different ones. Stdlib only and
offline, so CI needs no setup.

    python3 database/scripts/check_readme_flags.py
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
from manager.qlever import server_command  # noqa: E402  (standard library only)

README = HERE / "README.md"

# Flags intentionally absent from the table (none today; listed so adding one is a
# deliberate edit rather than a silent omission).
UNDOCUMENTED: set[str] = set()


def flags_from_code() -> dict[str, str | None]:
    # The parts that differ per start, as the README writes them.
    tokens = server_command("data/index/<time>/anthology", 7016, "$SPARQL_ACCESS_TOKEN")[1:]
    flags: dict[str, str | None] = {}
    i = 0
    while i < len(tokens):
        if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
            flags[tokens[i]] = tokens[i + 1]
            i += 2
        else:
            flags[tokens[i]] = None  # valueless, e.g. --enable-metrics
            i += 1
    return flags


_ROW = re.compile(r"^\|\s*`(-{1,2}[A-Za-z][A-Za-z-]*)`\s*\|\s*(.*?)\s*\|", re.MULTILINE)


def flags_from_readme() -> dict[str, str | None]:
    flags: dict[str, str | None] = {}
    for flag, value in _ROW.findall(README.read_text()):
        value = value.strip().strip("`")
        flags[flag] = None if value in {"", "—", "-"} else value
    return flags


def main() -> int:
    code, doc = flags_from_code(), flags_from_readme()
    problems = []
    for flag in sorted(set(code) | set(doc)):
        if flag in UNDOCUMENTED:
            continue
        if flag not in doc:
            problems.append(f"  {flag}: passed as {code[flag]!r} by manager/qlever.py but ABSENT from the README table")
        elif flag not in code:
            problems.append(f"  {flag}: documented as {doc[flag]!r} but NOT passed by manager/qlever.py")
        elif code[flag] != doc[flag]:
            problems.append(f"  {flag}: manager/qlever.py passes {code[flag]!r}, README says {doc[flag]!r}")
    if problems:
        print("database/README.md's server flag table is out of step with manager/qlever.py:\n")
        print("\n".join(problems))
        print("\nUpdate the table in README.md's 'Server flags' section.")
        return 1
    print(f"flag table matches manager/qlever.py ({len(code)} flags)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
