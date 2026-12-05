# Nested English proof explanation

This local prototype elaborates a trusted Lean file, selects one theorem, and
renders an English outline with expandable steps. The conversion uses Lean
proof states and fixed rules. It does not call a model or modify the proof.

From a repository checkout, using the Lean toolchain appropriate for the input:

```sh
python -m pals_agent.nested_proof_explanation \
  testdata/nested-proof/injective_composition.lean \
  PalsProofFixtures.compositionReflectsEquality > /tmp/pals-proof.html
```

Open the resulting HTML locally. Use `--format text` to read the English proof
with its nested blocks, `--format json` to inspect the data, or
`--lean /path/to/lean` to select the executable. For a file that imports a Lake
dependency, run the command from that package's `lake env` and make the
checked-out Python package importable. The bundled example uses Lean core and
was checked with Lean 4.32.0-rc1. Lean elaborates the file and may run its
metaprograms. Use trusted local input.

Version 1 stores the theorem, source SHA-256, Lean version, and ordered
`children`. A step refers to an earlier step through `dependsOn` only when the
extractor can link a referenced local fact to its introduction. IDs are local
to one artifact. Source spans are half-open UTF-8 byte offsets. The
`explanations` map holds the language-specific strings by ID.

A step can expose its Lean source and the recorded before/after goals. Unknown
or automated tactics can still expose this evidence without reconstructing
their internal argument. A term proof without tactics is exposed as a single
proof term. The JSON includes the theorem's recorded axiom dependencies.
The trace is partial: missing dependency links do not imply independence.

The proof starts with the theorem's parameters, hypotheses, and conclusion
when Lean exposes the declaration context. An introduction adds variables and
hypotheses at its actual position in the proof. For supported applications of
local hypotheses, the English includes the hypothesis used as well as the
instantiated arguments. The viewer marks an exposition as partial when a step
requires reading Lean evidence.

For supported applications, the trace can include the rule and propositions
taken from Lean's assigned proof term. A completed inference can display its
instantiated premises and conclusion without a per-lemma template. For an open
`apply`, the renderer presents the premises as sufficient only when the
extractor matches the unresolved obligations to the displayed proof arguments.
A missing witness or implicit value can leave an additional obligation.

The renderer can append a conventional name from an explicit declaration-name
catalog or a bold title at the start of the declaration's own Lean docstring.
The trace reports the source of the display name. The fully qualified Lean
declaration remains in the evidence panel. An incidental mention in the
docstring does not supply a name. A local hypothesis with type
`Function.Injective g` can still be rendered as “By injectivity of g.”

The prototype has no API, persistence, or chat integration.

## Source-bound artifact

`--format artifact` exports `pals.proof-trace.v1` for trusted local proof files.
Set `--workspace` to the installed Lake project and `--profile` to its PALS
profile. For example, with the pinned Mathlib workspace available:

```sh
python -m pals_agent.nested_proof_explanation \
  testdata/odd-power-strict-mono-recipe-v1/proofs/odd_power_strictly_increasing_sign_cases.lean \
  odd_power_strictly_increasing_sign_cases \
  --format artifact --workspace lean-workspace --profile mathlib-4.32
```

The command checks the workspace pins and runs PALS's Lean verifier on the
input bytes. It then extracts a trace from a snapshot of those bytes and
validates each source span and proof-step reference. The original source is
stored once. A step carries its text, nested steps, dependency IDs and a
half-open UTF-8 byte span into that source. Imported rule references can carry
the actual Lean module. The verification block records the profile, library
pins and trust measurements this verifier actually recorded. A null trust
record represents missing measurement.

The command binds a local result. A live response requires matching the
accepted verification record and source digest inside the deployed boundary.
