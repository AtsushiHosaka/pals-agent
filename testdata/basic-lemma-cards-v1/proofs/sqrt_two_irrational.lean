import Mathlib

theorem basic_sqrt_two_irrational : Irrational (Real.sqrt 2) := by
  rintro ⟨q, hq⟩
  have hq2 : q ^ 2 = 2 := by
    have h : (q : ℝ) ^ 2 = 2 := by rw [hq]; exact Real.sq_sqrt (by norm_num)
    exact_mod_cast h
  have key : q.num ^ 2 = 2 * (q.den : ℤ) ^ 2 := by
    have hd : (q.den : ℚ) ≠ 0 := by exact_mod_cast q.den_nz
    have h : ((q.num : ℚ) / (q.den : ℚ)) ^ 2 = 2 := by rw [Rat.num_div_den]; exact hq2
    rw [div_pow, div_eq_iff (pow_ne_zero 2 hd)] at h
    exact_mod_cast h
  have even_of_sq : ∀ m : ℤ, 2 ∣ m ^ 2 → 2 ∣ m := by
    intro m hm
    rcases Int.even_or_odd m with ⟨k, hk⟩ | ⟨k, hk⟩
    · exact ⟨k, by omega⟩
    · have h1 : m ^ 2 = 2 * (2 * k ^ 2 + 2 * k) + 1 := by rw [hk]; ring
      omega
  obtain ⟨a, ha⟩ := even_of_sq q.num ⟨(q.den : ℤ) ^ 2, key⟩
  have h2 : (q.den : ℤ) ^ 2 = 2 * a ^ 2 := by
    have h : (2 * a) ^ 2 = 2 * (q.den : ℤ) ^ 2 := by rw [← ha]; exact key
    linarith
  have hden : (2 : ℤ) ∣ (q.den : ℤ) := even_of_sq _ ⟨a ^ 2, h2⟩
  have hnum : 2 ∣ q.num.natAbs := by omega
  have hden' : 2 ∣ q.den := by omega
  have h1 : 2 ∣ Nat.gcd q.num.natAbs q.den := Nat.dvd_gcd hnum hden'
  rw [q.reduced] at h1
  omega
