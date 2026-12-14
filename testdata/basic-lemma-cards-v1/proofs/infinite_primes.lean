import Mathlib

theorem basic_infinite_primes : ∀ n : ℕ, ∃ p : ℕ, Nat.Prime p ∧ n < p := by
  intro n
  have hfac : 0 < Nat.factorial n := Nat.factorial_pos n
  have hne : Nat.factorial n + 1 ≠ 1 := by omega
  have hp : Nat.Prime (Nat.minFac (Nat.factorial n + 1)) := Nat.minFac_prime hne
  refine ⟨Nat.minFac (Nat.factorial n + 1), hp, ?_⟩
  by_contra hle
  have h1 : Nat.minFac (Nat.factorial n + 1) ∣ Nat.factorial n :=
    Nat.dvd_factorial hp.pos (by omega)
  have h2 : Nat.minFac (Nat.factorial n + 1) ∣ 1 :=
    (Nat.dvd_add_right h1).mp (Nat.minFac_dvd _)
  exact hp.not_dvd_one h2
