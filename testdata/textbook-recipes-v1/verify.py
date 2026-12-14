"""Compile every card with the pinned Lean and audit its axioms.

Local compiler evidence only, never an admission receipt or a publication. Calls the pinned
Lean executable directly, so it does not build, fetch or write to the reused Lean project.

Several cards share one Lean process so that Mathlib is imported once per batch. Each card
keeps its own section: the exact materialized `example`, then the same proof as a named
theorem for `#print axioms`. A card that does not pass in its batch is compiled again alone.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from publication import ROOT, load_cards, manifest, shared

ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
RECORD = ROOT / "verified.json"
_MESSAGE = re.compile(r"^Main\.lean:(\d+):\d+: (error|warning)", re.M)


def source_sha256(card: dict) -> str:
    return shared.sha(shared.materialize(manifest(card)))


def compile_batch(cards: list[dict], lean: Path, environment: dict) -> list[tuple[dict, str]]:
    """Return (card, problem) pairs; an empty problem means the card passed."""
    source, spans = "import Mathlib\n", []
    for index, card in enumerate(cards):
        body = f"{card['target']} := {card['proof']}"
        block = (
            f"\nsection\nexample : {body}\n\ntheorem pals_card_check_{index} : {body}\n"
            f"#print axioms pals_card_check_{index}\nend\n"
        )
        start = source.count("\n") + 1
        source += block
        spans.append((start, source.count("\n")))
    with tempfile.TemporaryDirectory(prefix="pals-textbook-cards-") as directory:
        (Path(directory) / "Main.lean").write_text(source)
        try:
            result = subprocess.run(
                [str(lean), "--threads=1", "Main.lean"],
                env=environment,
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=120 + 60 * len(cards),
            )
        except subprocess.TimeoutExpired:
            return [(card, "timeout") for card in cards]
    output = result.stdout + result.stderr
    lines = [(int(line), kind) for line, kind in _MESSAGE.findall(output)]
    out = []
    for index, (card, (start, end)) in enumerate(zip(cards, spans, strict=True)):
        name = f"'pals_card_check_{index}'"
        axioms = None
        if f"{name} does not depend on any axioms" in output:
            axioms = set()
        elif f"{name} depends on axioms: [" in output:
            listed = output.split(f"{name} depends on axioms: [", 1)[1].split("]", 1)[0]
            axioms = {item.strip() for item in listed.split(",")}
        problems = sorted({kind for line, kind in lines if start <= line <= end})
        if axioms is None or not axioms <= ALLOWED_AXIOMS:
            problems.append(f"axioms={sorted(axioms) if axioms is not None else None}")
        out.append((card, " ".join(problems)))
    # A failure that no card explains (import, parse, crash) fails the whole batch.
    if result.returncode != 0 and not any(problem for _, problem in out):
        return [(card, f"exit={result.returncode}") for card in cards]
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--lean-binary", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--batch", type=int, default=25)
    parser.add_argument("--ids", nargs="*", help="compile only these card ids")
    parser.add_argument("--write-record", action="store_true", help="rewrite verified.json")
    args = parser.parse_args()
    cards = load_cards()
    if args.ids:
        unknown = set(args.ids) - {card["id"] for card in cards}
        if unknown:
            raise ValueError(f"unknown card ids: {sorted(unknown)}")
        cards = [card for card in cards if card["id"] in set(args.ids)]
    project = args.project.resolve(strict=True)
    fingerprint = shared.EXPECTED_TOOLCHAIN["fingerprint"]
    if (
        shared.sha((project / "lake-manifest.json").read_bytes())
        != (fingerprint["lake_manifest_sha256"])
    ):
        raise ValueError("lake-manifest.json differs from the pinned toolchain")
    lean = args.lean_binary.resolve(strict=True)
    version = subprocess.run(
        [str(lean), "--version"], capture_output=True, text=True, check=True, timeout=10
    ).stdout
    if f"version {fingerprint['lean_version'].split(':v')[1]}," not in version:
        raise ValueError("Lean compiler version differs")
    packages = project / ".lake/packages"
    environment = {
        **os.environ,
        "LEAN_PATH": ":".join(str(p) for p in sorted(packages.glob("*/.lake/build/lib/lean"))),
    }

    def run(batches: list[list[dict]]) -> list[tuple[dict, str]]:
        with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
            done = []
            for count, part in enumerate(
                pool.map(lambda b: compile_batch(b, lean, environment), batches), 1
            ):
                done += part
                print(f"batch {count}/{len(batches)}", flush=True)
            return done

    size = max(1, args.batch)
    results = run([cards[i : i + size] for i in range(0, len(cards), size)])
    suspects = [card for card, problem in results if problem]
    if suspects and size > 1:
        alone = dict((card["id"], problem) for card, problem in run([[c] for c in suspects]))
        results = [(card, alone.get(card["id"], problem)) for card, problem in results]
    failed = {card["id"]: problem for card, problem in results if problem}
    for identifier, problem in failed.items():
        print(identifier, "FAILED", problem)
    print(f"{len(results) - len(failed)}/{len(results)} verified")
    if args.write_record and not args.ids and not failed:
        record = {card["id"]: source_sha256(card) for card, _ in results}
        RECORD.write_text(json.dumps(record, indent=0, sort_keys=True) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
