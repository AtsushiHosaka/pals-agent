-- The retained InfoTree includes the abandoned attempt, although it is not part of the proof.
theorem backtracking (P : Prop) : P → P := by
  first
  | intro abandoned
    fail "discard this attempt"
  | intro kept
    exact kept
