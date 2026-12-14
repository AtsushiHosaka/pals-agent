import Mathlib

theorem basic_bernoulli_natural_power : ∀ (x : ℝ) (n : ℕ), -1 ≤ x → 1 + n * x ≤ (1 + x) ^ n := by
  intro x n hx
  induction n with
  | zero => simp
  | succ n ih =>
    have h1 : 0 ≤ 1 + x := by linarith
    have h2 : (1 + (n : ℝ) * x) * (1 + x) ≤ (1 + x) ^ n * (1 + x) := mul_le_mul_of_nonneg_right ih h1
    have h3 : 0 ≤ (n : ℝ) * x ^ 2 := mul_nonneg (Nat.cast_nonneg n) (sq_nonneg x)
    rw [pow_succ]
    push_cast
    nlinarith
