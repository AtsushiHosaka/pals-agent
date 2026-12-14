"""Compile each exact materialization and audit its theorem's axioms.

Local compiler evidence only, never an admission receipt or a publication. Calls the pinned
Lean executable directly, so it does not build, fetch or write to the reused Lean project.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
from pathlib import Path

from publication import ROOT, shared

from pals_agent.breadth_evaluation import environment_binding, load_corpus

ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--lean-binary", type=Path, required=True)
    args = parser.parse_args()
    corpus = load_corpus(ROOT / "corpus.json")
    project = args.project.resolve(strict=True)
    environment_binding(corpus, project)
    binary = args.lean_binary.resolve(strict=True)
    version = subprocess.run(
        [str(binary), "--version"], capture_output=True, text=True, check=True, timeout=10
    ).stdout
    if "version 4.32.0-rc1" not in version:
        raise ValueError("Lean compiler version differs")
    packages = project / ".lake/packages"
    environment = {
        **os.environ,
        "LEAN_PATH": ":".join(str(p) for p in sorted(packages.glob("*/.lake/build/lib/lean"))),
    }
    failed = 0
    with tempfile.TemporaryDirectory(prefix="basic-lemma-cards-") as directory:
        lean = Path(directory) / "Main.lean"
        for case in corpus.cases:
            manifest = shared.read_object(ROOT / "publication" / (case.identifier + ".json"))
            sources = (
                shared.materialize(manifest).decode(),
                case.source + "\n#print axioms " + case.theorem_name + "\n",
            )
            outputs = []
            for source in sources:
                lean.write_text(source)
                result = subprocess.run(
                    [str(binary), str(lean)],
                    env=environment,
                    cwd=directory,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                outputs.append(result.stdout + result.stderr)
                if result.returncode != 0 or "warning" in outputs[-1]:
                    break
            prefix = f"'{case.theorem_name}' depends on axioms: ["
            audit = outputs[-1]
            axioms = None
            if len(outputs) == 2 and result.returncode == 0:
                if f"'{case.theorem_name}' does not depend on any axioms" in audit:
                    axioms = set()
                elif prefix in audit:
                    listed = audit.split(prefix, 1)[1].split("]", 1)[0]
                    axioms = {name.strip() for name in listed.split(",")}
            passed = axioms is not None and axioms <= ALLOWED_AXIOMS
            failed += not passed
            print(case.identifier, "OK" if passed else "FAILED", sorted(axioms or []), flush=True)
            if not passed:
                print(audit)
    print(f"{len(corpus.cases) - failed}/{len(corpus.cases)} verified")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
