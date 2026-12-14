import Mathlib

theorem basic_const_div_nat_tendsto_zero : ∀ c : ℝ, Filter.Tendsto (fun n : ℕ => c / (n : ℝ)) Filter.atTop (nhds 0) := by
  intro c
  rw [Metric.tendsto_atTop]
  intro ε hε
  obtain ⟨N, hN⟩ := exists_nat_gt (|c| / ε)
  refine ⟨N, fun n hn => ?_⟩
  have h1 : |c| / ε < (n : ℝ) := lt_of_lt_of_le hN (by exact_mod_cast hn)
  have h2 : 0 ≤ |c| / ε := div_nonneg (abs_nonneg c) hε.le
  have hnpos : (0 : ℝ) < n := lt_of_le_of_lt h2 h1
  rw [Real.dist_eq, sub_zero, abs_div, abs_of_pos hnpos, div_lt_iff₀ hnpos]
  rw [div_lt_iff₀ hε] at h1
  linarith
