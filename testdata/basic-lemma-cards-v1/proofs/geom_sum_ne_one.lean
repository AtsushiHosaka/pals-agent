import Mathlib

theorem basic_geom_sum_ne_one : ∀ (a r : ℝ) (n : ℕ), r ≠ 1 → ∑ k ∈ Finset.Icc 1 n, a * r ^ (k - 1) = a * (r ^ n - 1) / (r - 1) := by
  intro a r n hr
  have hr1 : r - 1 ≠ 0 := sub_ne_zero.mpr hr
  induction n with
  | zero => simp
  | succ n ih =>
    rw [Finset.sum_Icc_succ_top (by omega), ih, Nat.add_sub_cancel]
    field_simp
    ring
