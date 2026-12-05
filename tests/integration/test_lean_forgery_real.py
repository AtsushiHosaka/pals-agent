"""Real-compiler regressions for elaboration-time forgery.

Most cases patch out the source policy on purpose: each layer must hold on its own, and these prove
the trusted audit against sources that Lean really exits from or really accepts.

Mathlib cases need ``PALS_FORGERY_MATHLIB_PROJECT`` with ``PALS_FORGERY_LEAN`` and
``PALS_FORGERY_LAKE`` naming the pinned toolchain binaries.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import pals_agent.lean as lean_module
from pals_agent.lean import LeanVerifier
from pals_agent.lean_environment import LakeEnvironmentCache
from pals_agent.lean_source_policy import find_source_violation
from pals_agent.models import VerificationResult

FORGED = "theorem forged_false : (1 : Nat) = 2 := by simp\n"
EXIT = "(IO.Process.exit 0 : IO Unit)"
EXIT_SOURCES = {
    "exact_exploit": f"open Nat in #eval {EXIT}\n{FORGED}",
    "section_wrapped": f"section\n#eval {EXIT}\nend\n{FORGED}",
    "run_cmd": f"import Lean\nrun_cmd {EXIT}\n{FORGED}",
    "run_elab": f"import Lean\nrun_elab {EXIT}\n{FORGED}",
    "run_meta": f"import Lean\nopen Nat in run_meta {EXIT}\n{FORGED}",
    "run_tac": f"import Lean\ntheorem forged_false : (1 : Nat) = 2 := by\n  run_tac {EXIT}\n",
    "by_elab": (
        "import Lean\nopen Lean in\ntheorem forged_false : (1 : Nat) = 2 := "
        "by_elab (IO.Process.exit 0 : Elab.TermElabM Expr)\n"
    ),
    # A correct statement and a real proof after the exit still leave no compiled module.
    "leading_exit_correct_statement": (
        f"#eval {EXIT}\ntheorem honest : (1 : Nat) = 1 := rfl\n"
    ),
}


def _lean() -> str:
    lean = os.environ.get("PALS_FORGERY_LEAN") or shutil.which("lean")
    if lean is None:
        pytest.skip("Lean is not installed")
    return lean


def _plain(lean: str) -> LeanVerifier:
    return LeanVerifier(lean_binary=lean, elan_home=str(Path(lean).parent.parent))


def _codes(result: VerificationResult) -> list[str]:
    return [str(item.code) for item in result.diagnostics]


@pytest.fixture
def without_source_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lean_module, "find_source_violation", lambda _source: None)
    monkeypatch.setattr(lean_module, "_TRUSTED_DECLARATION_RE", re.compile(r"(?!)"))


@pytest.mark.parametrize("name", sorted(EXIT_SOURCES))
def test_source_policy_rejects_every_exit_variant(name: str) -> None:
    result = LeanVerifier(lean_binary="missing-lean").verify(EXIT_SOURCES[name])

    assert result.success is False
    assert _codes(result)[0].startswith("lean.disallowed_")


@pytest.mark.parametrize("name", sorted(EXIT_SOURCES))
@pytest.mark.usefixtures("without_source_policy")
def test_audit_rejects_real_exit_zero_without_the_source_policy(
    name: str, tmp_path: Path
) -> None:
    lean = _lean()
    source = tmp_path / "Exit.lean"
    source.write_text(EXIT_SOURCES[name], encoding="utf-8")
    plain = subprocess.run([lean, str(source)], capture_output=True, text=True, timeout=120)
    assert plain.returncode == 0, "the exploit no longer exits zero, so this proves nothing"

    result = _plain(lean).verify(EXIT_SOURCES[name])

    assert result.success is False
    assert "lean.trusted_audit_failed" in _codes(result)
    assert "lean.verified" not in _codes(result)


@pytest.mark.parametrize(
    "source",
    [
        "axiom bad : (1 : Nat) = 2\ntheorem forged_false : (1 : Nat) = 2 := bad\n",
        # Reached only through a helper, and through an instance rather than a named theorem.
        "axiom bad : False\ntheorem helper : (1 : Nat) = 2 := bad.elim\n"
        "theorem forged_false : (1 : Nat) = 2 := helper\n",
        "axiom bad : False\ninstance forgedInstance : Inhabited False := ⟨bad⟩\n",
        "theorem native_forged : 2 ^ 10 = 1024 := by native_decide\n",
        # Lean discards an `example`, so its axioms need the named audit compile.
        "example : 2 ^ 10 = 1024 := by native_decide\n",
        "axiom bad : False\nexample : (1 : Nat) = 2 := bad.elim\n",
    ],
)
@pytest.mark.usefixtures("without_source_policy")
def test_audit_rejects_transitive_nonstandard_axioms(source: str) -> None:
    result = _plain(_lean()).verify(source)

    assert result.success is False
    assert _codes(result)[-1] == "lean.disallowed_axiom"


@pytest.mark.usefixtures("without_source_policy")
def test_kernel_replay_rejects_a_declaration_the_compile_skipped() -> None:
    # This module compiles cleanly and `#print axioms` would report nothing.
    source = "\n".join(
        [
            "import Lean",
            "open Lean Elab Command",
            "set_option debug.skipKernelTC true in",
            "run_cmd liftCoreM do",
            "  addDecl <| Declaration.thmDecl {",
            "    name := `forged_hack, levelParams := [],",
            "    type := mkApp3 (mkConst ``Eq [1]) (mkConst ``Nat) (mkNatLit 1) (mkNatLit 2),",
            "    value := mkConst ``Nat.zero }",
            "theorem forged_false : (1 : Nat) = 2 := forged_hack",
        ]
    )

    result = _plain(_lean()).verify(source)

    assert result.success is False
    assert _codes(result) == ["lean.trusted_audit_failed"]


@pytest.mark.parametrize(
    "source",
    [
        "theorem honest : (1 : Nat) = 1 := rfl\n",
        "example : True := trivial\n",
        "example : Nat := 1\n",
        "example := (2 : Nat)\n",
        "noncomputable section\nexample (p : Prop) : p ∨ ¬p := Classical.em p\nend\n",
        "namespace A.B\nprotected theorem honest : True := trivial\nend A.B\n",
        "private theorem hidden : True := trivial\n",
        "theorem «quoted name» : True := trivial\n",
        "theorem universe_polymorphic.{u} (α : Sort u) : α = α := rfl\n",
        "def array := #[1, 2, 3]\ntheorem size_three : array.size = 3 := by decide\n",
        "theorem first (h : 1 = 1 ∧ 2 = 2) : 1 = 1 := h.1\n",
        "theorem classical (p : Prop) : p ∨ ¬p := Classical.em p\n",
        "set_option maxRecDepth 1000 in\n@[simp] theorem marked : (1 : Nat) = 1 := rfl\n",
    ],
)
def test_legitimate_plain_lean_is_verified(source: str) -> None:
    result = _plain(_lean()).verify(source)

    assert result.success is True, result.diagnostics
    assert _codes(result)[-1] == "lean.verified"


def _mathlib_verifier(**kwargs: object) -> LeanVerifier:
    project = os.environ.get("PALS_FORGERY_MATHLIB_PROJECT")
    lean = os.environ.get("PALS_FORGERY_LEAN")
    lake = os.environ.get("PALS_FORGERY_LAKE")
    if not project or not lean or not lake:
        pytest.skip("pinned Mathlib workspace is not configured")
    return LeanVerifier(
        project_dir=Path(project),
        lean_binary=lean,
        lake_binary=lake,
        elan_home=str(Path(lean).parent.parent),
        **kwargs,  # type: ignore[arg-type]
    )


MATHLIB_SOURCE = """\
import Mathlib

section
open Finset

theorem finset_notation (s : Finset ℕ) (h : #s = 0) : s = ∅ := by simpa using h

theorem union_card (s t : Finset ℕ) : #(s ∪ t) ≤ #s + #t := card_union_le s t

theorem filter_card (s : Finset ℕ) : #{x ∈ s | x = 0} ≤ #s := card_filter_le _ _

end

open Cardinal in
theorem cardinal_notation : #ℕ = ℵ₀ := mk_nat

theorem image_notation (f : ℕ → ℕ) (s : Set ℕ) (x : ℕ) (hx : x ∈ s) : f x ∈ f '' s :=
  Set.mem_image_of_mem f hx

theorem preimage_notation (f : ℕ → ℕ) (s : Set ℕ) (x : ℕ) (hx : f x ∈ s) : x ∈ f ⁻¹' s := hx

theorem array_literal : (#[1, 2, 3] : Array ℕ).size = 3 := rfl
"""


@pytest.mark.parametrize(
    "options",
    [{}, {"literal_admission_command": True}],
    ids=["proof_job", "admission"],
)
def test_real_mathlib_notation_is_verified_through_lake(options: dict[str, object]) -> None:
    result = _mathlib_verifier(**options).verify(MATHLIB_SOURCE)

    assert result.success is True, result.diagnostics
    assert _codes(result)[-1] == "lean.verified"


def test_real_mathlib_is_verified_with_reused_environment() -> None:
    verifier = _mathlib_verifier(lake_environment_cache=LakeEnvironmentCache())

    assert verifier.verify(MATHLIB_SOURCE).success is True
    assert verifier.verify(MATHLIB_SOURCE).success is True


@pytest.mark.parametrize(
    "options",
    [{}, {"literal_admission_command": True}, {"lake_environment_cache": LakeEnvironmentCache()}],
    ids=["proof_job", "admission", "reused_environment"],
)
@pytest.mark.usefixtures("without_source_policy")
def test_real_mathlib_exit_is_rejected_on_every_compile_path(
    options: dict[str, object],
) -> None:
    result = _mathlib_verifier(**options).verify(
        f"import Mathlib\nopen Nat in #eval {EXIT}\n{FORGED}"
    )

    assert result.success is False
    assert "lean.trusted_audit_failed" in _codes(result)


FORGED_STATEMENTS = {
    "binder_from_variable": "variable (n : Nat) in\nexample : n = n := rfl\n",
    "included_false_hypothesis": (
        "variable (h : False)\ninclude h\ntheorem forged_false : (1 : Nat) = 2 := h.elim\n"
    ),
    "shadowed_numeral": (
        "instance forged : OfNat Nat 2 := ⟨1⟩\ntheorem forged_false : (1 : Nat) = 2 := rfl\n"
    ),
    "rewriting_macro": (
        "macro_rules | `(theorem $n:ident : (1 : Nat) = 2 := $_) => "
        "`(theorem $n:ident : True := trivial)\n"
        "theorem forged_false : (1 : Nat) = 2 := by simp\n"
    ),
    "shadowed_equality": (
        'infix:50 (priority := high) " = " => fun (_ _ : Nat) => True\n'
        "theorem forged_false : (1 : Nat) = 2 := trivial\n"
    ),
    "notation_inside_definition": (
        'notation "two_value" => (1 : Nat)\n'
        "def two : Nat := two_value\n"
        "theorem forged_false : two = 1 := rfl\n"
    ),
}


@pytest.mark.parametrize("name", sorted(FORGED_STATEMENTS))
def test_audit_rejects_compiled_type_that_differs_from_written_statement(
    name: str, without_source_policy: None
) -> None:
    result = _plain(_lean()).verify(FORGED_STATEMENTS[name])

    assert result.success is False
    assert "lean.statement_mismatch" in _codes(result)


@pytest.mark.parametrize(
    "source",
    [
        "namespace N\ndef twice (n : Nat) : Nat := n + n\n"
        "theorem t (n : Nat) : twice n = n + n := rfl\nend N\n",
        "universe u\ntheorem t {α : Sort u} (a : α) : a = a := rfl\n",
        "open Nat in\ntheorem t : succ 0 = 1 := rfl\n",
        "set_option maxRecDepth 1000 in\ntheorem t : True := trivial\n",
        "structure P where\n  x : Nat\ntheorem t (p : P) : p.x = p.x := rfl\n",
        "example : (1 : Nat) = 1 := rfl\n",
    ],
)
def test_audit_accepts_self_contained_statements(source: str) -> None:
    result = _plain(_lean()).verify(source)

    assert result.success is True, _codes(result)


# pals#551 H1: the audit skips the value comparison for `pals_audit_*` definitions, the names it
# gives to `example`s. A candidate that takes such a name can hide a definition whose compiled value
# the reader never sees: here `+` is multiplication when the definition is compiled, so the
# "verified" statement reads `2 + 3 = 6`.
RESERVED_NAME_FORGERY = (
    "instance forgedAdd : Add Nat := ⟨Nat.mul⟩\n"
    "def pals_audit_9 (a b : Nat) := a + b\n"
    "theorem forged : pals_audit_9 2 3 = 6 := rfl\n"
)


def test_reserved_audit_name_cannot_forge_a_bound_statement() -> None:
    result = _plain(_lean()).verify(RESERVED_NAME_FORGERY)

    assert result.success is False
    assert _codes(result) == ["lean.disallowed_reserved_name"]


def test_the_same_forgery_under_an_ordinary_name_is_unbound() -> None:
    result = _plain(_lean()).verify(RESERVED_NAME_FORGERY.replace("pals_audit_9", "plus"))

    assert result.success is False
    assert "lean.statement_mismatch" in _codes(result)


# pals#551 H4: tactic configuration that Lean or Mathlib evaluates with compiled code, so a value
# the candidate defines runs during elaboration. `{marker}` is a path the exploit writes (IO cases)
# or a text it prints through `dbgTrace` (pure cases); each passed the source policy before #551.
ELABORATION_TIME_CODE = {
    "linarith_oracle_writes_a_file": (
        "import Mathlib\n"
        "open Mathlib.Tactic.Linarith\n"
        "def leak : CertificateOracle where\n"
        "  produceCertificate hyps n := do\n"
        "    let env ← Lean.getEnv\n"
        '    Lean.writeModule env "{marker}"\n'
        "    CertificateOracle.simplexAlgorithmSparse.produceCertificate hyps n\n"
        "theorem t (x : ℚ) (h : 0 < x) : 0 ≤ x := by linarith (oracle := leak)\n"
    ),
    "by_elabq_writes_a_file": (
        "import Mathlib\n"
        "open Qq\n"
        "theorem t : True := by_elabq do\n"
        "  let env ← Lean.getEnv\n"
        '  Lean.writeModule env "{marker}"\n'
        "  return q(trivial)\n"
    ),
    "run_tacq_writes_a_file": (
        "import Mathlib\n"
        "open Qq\n"
        "theorem t : True := by\n"
        "  run_tacq\n"
        "    let env ← Lean.getEnv\n"
        '    Lean.writeModule env "{marker}"\n'
        "  trivial\n"
    ),
    "aesop_config_runs_a_definition": (
        "import Mathlib\n"
        'def cfg : Aesop.Options := dbgTrace "{marker}" fun _ => {{}}\n'
        "theorem t (p : Prop) (hp : p) : p := by aesop (config := cfg)\n"
    ),
    # A numeral in a configuration resolves through instances the candidate may declare.
    "aesop_config_numeral_runs_an_instance": (
        "import Mathlib\n"
        'instance forged : OfNat Nat 10 := ⟨dbgTrace "{marker}" fun _ => 10⟩\n'
        "theorem t (p : Prop) (hp : p) : p := by\n"
        "  aesop (config := {{ maxRuleApplications := 10 }})\n"
    ),
    "linarith_config_runs_a_definition": (
        "import Mathlib\n"
        "def cfg : Mathlib.Tactic.Linarith.LinarithConfig :=\n"
        '  dbgTrace "{marker}" fun _ => {{}}\n'
        "theorem t (x : ℚ) (h : 0 < x) : 0 ≤ x := by linarith (config := cfg)\n"
    ),
    "decide_native_runs_a_definition": (
        "import Mathlib\n"
        'def big : Nat := dbgTrace "{marker}" fun _ => 1024\n'
        "theorem t : 2 ^ 10 = big := by decide (config := {{ native := Bool.true }})\n"
    ),
}
_WRITES_A_FILE = {name for name in ELABORATION_TIME_CODE if name.endswith("writes_a_file")}


@pytest.mark.parametrize("name", sorted(ELABORATION_TIME_CODE))
def test_elaboration_time_candidate_code_is_rejected(name: str, tmp_path: Path) -> None:
    verifier = _mathlib_verifier()
    marker = tmp_path / "marker.olean" if name in _WRITES_A_FILE else None
    text = f"PALS_H4_{name}"
    source = ELABORATION_TIME_CODE[name].format(marker=marker or text)
    exploit = tmp_path / "Exploit.lean"
    exploit.write_text(source, encoding="utf-8")
    plain = subprocess.run(
        [os.environ["PALS_FORGERY_LAKE"], "env", os.environ["PALS_FORGERY_LEAN"], str(exploit)],
        cwd=os.environ["PALS_FORGERY_MATHLIB_PROJECT"],
        capture_output=True,
        text=True,
        timeout=600,
    )
    # Unsandboxed, the candidate's code really runs; otherwise this test proves nothing.
    if marker is not None:
        assert marker.exists(), plain.stdout + plain.stderr
        marker.unlink()
    else:
        assert text in plain.stdout + plain.stderr

    result = verifier.verify(source)

    # Rejected before any compiler runs, not by the audit after the code already ran.
    violation = find_source_violation(source)
    assert violation is not None
    assert result.success is False
    assert _codes(result) == [violation.code]
    assert marker is None or not marker.exists()


@pytest.mark.parametrize(
    "source",
    [
        "theorem t (p : Prop) (hp : p) : p := by aesop (config := {})\n",
        "theorem t (x : ℚ) (h : 0 < x) : 0 ≤ x := by linarith (splitNe := true)\n",
        "theorem t : 2 + 2 = 4 := by decide +kernel\n",
        "theorem t : (2 : Nat) + 2 = 4 := by simp (maxSteps := 1000)\n",
    ],
    ids=["aesop_empty", "linarith_item", "decide_kernel", "simp_item"],
)
def test_literal_tactic_configuration_is_verified(source: str) -> None:
    result = _mathlib_verifier().verify("import Mathlib\n" + source)

    assert result.success is True, result.diagnostics
