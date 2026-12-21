namespace PalsProofFixtures

-- Composition reflects equality when each function is injective.
theorem compositionReflectsEquality {α β γ : Type} (f : α → β) (g : β → γ)
    (hf : Function.Injective f) (hg : Function.Injective g) (x y : α) :
    g (f x) = g (f y) ↔ x = y := by
  constructor
  · intro égalité
    have hInner : f x = f y := by
      apply hg
      exact égalité
    exact hf hInner
  · intro h
    rw [h]

theorem termIdentity (P : Prop) (h : P) : P := h

end PalsProofFixtures
