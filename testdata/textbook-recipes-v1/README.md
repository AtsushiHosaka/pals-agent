# Textbook Recipe candidates

3,280 propositions from school mathematics to undergraduate year four, each with a Lean proof and a
Japanese statement and answer. 3,246 come from the closed pals-agent#27 (head `80ccfad`), which was
set aside while catalog expansion was paused. Expansion resumed on 2026-12-14, and 34 cards were
added afterwards (see below).

These are candidates. None has been independently reviewed under the signed procedure, admitted,
indexed or published, so none of them is retrievable in any deployment.

| File | Content |
|---|---|
| `cards/<domain>.jsonl` | One card per line: statement, assumptions, quantifiers, conclusion, answer, proof outline, hard negative, Lean `target` and `proof` |
| `publication.py` | Writes `pals.recipe-authoring-manifest.v1` files for chosen ids, with the toolchain binding of `requested-math-seeds-v1`; `stored_answer(card)` is the answer text a search entry must store, so that `catalog-figures-v1` digests match |
| `verify.py` | Compiles the exact materialized sources with the pinned Lean and audits axioms |
| `verified.json` | SHA-256 of each materialized source that passed `verify.py` |
| `screen.py` | Static screening of the card text and the choice of a first batch |
| `first-batch-ids.txt` | 150 ids chosen by `screen.py` for mathematical review |

```sh
PYTHONPATH=. python testdata/textbook-recipes-v1/verify.py \
  --project lean-workspace --lean-binary ~/.elan/toolchains/leanprover--lean4---v4.32.0-rc1/bin/lean \
  --jobs 8 --write-record
```

`verify.py` allows only `propext`, `Classical.choice` and `Quot.sound` and treats a warning as a
failure. It puts several cards in one Lean process, each in its own `section`; admission still
compiles every manifest alone.

## Before publishing a card

- `cites_library_result` is a text heuristic: the proof is essentially one call to an existing
  Mathlib result. A card for beginners (`level` `middle`, `high` or `1`) must not rest on a theorem
  the learner has not studied, so 308 such cards need an elementary proof first.
- The answers were written and cross-checked by Claude sessions. They have not had the signed
  independent review.
- The published catalog shall not grow before the Terra second review is deployed, and needs the
  LRC-027 false-reuse run (parent repository, `specs/lean-recipe-catalog`).

## First batch

`PYTHONPATH=. python testdata/textbook-recipes-v1/screen.py --write` rebuilds `first-batch-ids.txt`.
A card is rejected when

- `unintroduced_symbol`: a variable letter of the answer is introduced by no formula or phrase of
  the answer itself;
- `outline_only`: the answer is shorter than 100 characters, or says that it is an outline, omits a
  step or takes a fact as known;
- `beginner_library_citation`: `level` is `middle`, `high` or `1` and `cites_library_result` is set.

The batch takes passing beginner cards in turn from each domain, ordered by the SHA-256 of the id.

These are text heuristics with false positives and false negatives. They do not check that an
answer is correct, complete or suited to the learner, and they replace neither the mathematical
review nor the conditions above. Being listed publishes and admits nothing. A catalog above 32
entries is ranked by pals-api, not by `recipe_local_retrieval`.

## Added on 2026-12-17

34 cards on topics that had no card: hyperbolic and inverse trigonometric functions, real power
series, general integration formulas, statements about data and the binomial distribution,
standard solution methods of differential equations, rotation matrices and powers of similar
matrices, Lagrange multipliers and Euclid's perfect numbers. Claude wrote them and they have had no
independent review. They share `publication.py`'s author principal with the imported cards.

The mean part of `binomial_distribution_mean_variance` overlaps
`expectation_trials_success_count`, which is stated on a product sample space. A second Claude
session checked the 36 cards first written and removed two repeats: the characteristic equation
(an instance of `det_zero_iff_nontrivial_kernel`) and the sum of squared deviations about the mean
(`sample_variance_algebra`).

## Left out of the import

- Seven cards whose id already exists in `basic-lemma-cards-v1`, which holds the newer version.
- 76 cards that compile but raise a linter warning (unused variables, overlapping instances,
  deprecated names). Their ids are in `excluded-linter-warnings.txt`.
- The Draft and OpenMath data of pals-agent#27. They need a vocabulary the verifier does not accept.

## Learning-order rewrites (pals#181)

Answers replaced by the rewrites of the 2026-11-03 learning-order audit. Lean targets and proofs
are unchanged, and the replaced answers that the audit marked as worth keeping as advanced proofs
are in `advanced-answers.jsonl`.

- 46 geometry cards: the rewrites that passed independent review and use no radians.
- 57 of the 63 algebra, analysis and entrance examination cards: reviewed for defects on
  2026-12-17, 10 of them after a correction to the proposed text.

Decisions of 2026-12-17 (pals#183), applied to the same cards:

- Radians stay only where the statement, assumptions or conclusion of a school card contains $\pi$;
  otherwise the answer uses degrees. This covers the 29 remaining geometry rewrites (12 keep
  radians, 17 are converted) and 23 further `middle` and `high` answers. One entrance examination
  card (`regular_polygon_chord_product`, complex exponential) keeps $\pi$.
- The four area theorem cards may take the area of a triangle as half of base times height.
- Six cards on real exponents state the exponential property that 数II accepts without proof and
  mark it as such. Their former rigorous answers are in `advanced-answers.jsonl`.

`convex_polygon_interior_angle_sum` and `convex_polygon_exterior_angle_sum` keep their former
answer: the convexity in the card is a sign condition that school tools do not connect to the
textbook definition. They stay with pals#183.
