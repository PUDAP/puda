"""Release check for the templates copied into deployments.

1. Every `puda==` pin in templates/edge/* and services/logger/** equals the
   SDK version in libs/python-sdk/pyproject.toml.
2. Every edge-template file list (template README "Files", the docs page and
   the puda-edge skill) matches the files tracked in templates/edge/<variant>.

Prints one line per problem and exits 1 if there are any. Run from the
repository root: `just check-templates`.
"""

import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VARIANTS = ("python", "python-gui")
# Documents that list a template's files, and the template they list.
LIST_DOCS = (
    ("apps/docs/docs/setup/integrating-a-new-machine.mdx", "python"),
    ("skills/puda-edge/references/driver.md", "python"),
    ("skills/puda-edge/references/gui-edge.md", "python-gui"),
)


def tracked(prefix: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", prefix], cwd=ROOT, capture_output=True, text=True, check=True)
    return out.stdout.split()


def main() -> int:
    problems = []
    sdk = tomllib.loads((ROOT / "libs/python-sdk/pyproject.toml").read_text())["project"]["version"]

    for path in tracked("templates/edge") + tracked("services/logger"):
        if not path.endswith("pyproject.toml"):
            continue
        for pin in re.findall(r'"puda(?:\[[^\]]*\])?==([^"]+)"', (ROOT / path).read_text()):
            if pin != sdk:
                problems.append(f"{path}: puda=={pin}, SDK is {sdk}")

    for variant in VARIANTS:
        prefix = f"templates/edge/{variant}/"
        files = sorted(p[len(prefix):] for p in tracked(prefix))
        readme = (ROOT / prefix / "README.md").read_text()
        section = readme.split("\n## Files\n", 1)[-1].split("\n## ", 1)[0]
        listed = sorted(re.findall(r"^- `([^`]+)`$", section, re.M))
        if listed != files:
            problems.append(f"{prefix}README.md: Files section differs from git ls-files {prefix}")
        for doc, listed_variant in LIST_DOCS:
            if listed_variant != variant:
                continue
            pattern = rf"templates/edge/{re.escape(variant)}/<file>\n\s*Files \(\d+\): (.+)"
            lists = re.findall(pattern, (ROOT / doc).read_text())
            if not lists:
                problems.append(f"{doc}: no {variant} file list found")
            elif any(sorted(line.split(", ")) != files for line in lists):
                problems.append(f"{doc}: {variant} file list differs from git ls-files {prefix}")

    for problem in problems:
        print(problem)
    print(f"{len(problems)} problem(s); SDK {sdk}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
