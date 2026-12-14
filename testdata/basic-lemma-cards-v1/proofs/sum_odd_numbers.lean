import Mathlib

theorem basic_sum_odd_numbers : ∀ n : ℕ, ∑ k ∈ Finset.Icc 1 n, (2 * (k : ℝ) - 1) = (n : ℝ) ^ 2 := by
  intro n
  induction n with
  | zero => simp
  | succ n ih =>
    rw [Finset.sum_Icc_succ_top (by omega), ih]
    push_cast
    ring
