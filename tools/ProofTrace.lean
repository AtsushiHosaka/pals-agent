import Lean

/-!
Extract source-backed proof states from trusted Lean input.

Use the Lean version of the input project. In a Lake project, run this command
through `lake env` so Lean can resolve the project's imports:

`lake env lean --run /path/to/ProofTrace.lean /path/to/Input.lean Namespace.theoremName`

The extractor elaborates the input and therefore may execute its metaprograms.
-/

open Lean Elab Meta

namespace PalsProofTrace

private def sourceSpan (source : String) (stx : Syntax) : Option Syntax.Range := do
  let range ← stx.getRange? (canonicalOnly := true)
  guard (range.start < range.stop && range.stop.byteIdx <= source.utf8ByteSize)
  return range

private def spanJson (range : Syntax.Range) : Json :=
  Json.mkObj [
    ("start", toJson range.start.byteIdx),
    ("end", toJson range.stop.byteIdx)
  ]

private def renderGoals (ctx : ContextInfo) (mctx : MetavarContext)
    (goals : List MVarId) : IO (Array String) :=
  { ctx with mctx }.runMetaM {} do
    goals.toArray.mapM fun goal => return (← Meta.ppGoal goal).pretty

private def knownConcept (name : Name) : Bool :=
  [`Function.Injective, `Function.Surjective, `Function.Bijective,
    `Continuous, `ContinuousAt, `ContinuousWithinAt, `ContinuousOn, `UniformContinuous,
    `StrictMono, `Monotone, `StrictAnti, `Antitone,
    `Finite, `Nonempty, `Set, `Set.Subset, `FiniteDimensional, `Module.Finite,
    `Differentiable, `DifferentiableAt, `DifferentiableOn, `DifferentiableWithinAt, `HasDerivAt,
    `IsCompact, `CompactSpace, `ConnectedSpace, `IsConnected, `IsClopen, `IsClosed, `IsOpen, `IsHomeomorph,
    `IsAlgClosed, `IsReduced, `Bornology.IsBounded, `T2Space, `IsIdempotentElem,
    `HasSubset.Subset, `Membership.mem, `CategoryTheory.CommSq,
    `Function.LeftInverse, `Function.RightInverse, `Nontrivial, `IsClosedMap,
    `Commute, `IsUnit, `Filter.Tendsto].contains name

private def canonicalSetRelation (name : Name) (args : Array Expr) : Bool :=
  if name == `HasSubset.Subset then
    (args[1]?.bind (·.getAppFn.constName?)) == some `Set.instHasSubset
  else if name == `Membership.mem then
    (args[2]?.bind (·.getAppFn.constName?)) == some `Set.instMembership
  else
    true

/-- Keep notation as data only where the head and its imported meaning were both observed. -/
private def tendstoPresentation (args : Array Expr) :
    MetaM (Option (String × Array String)) := do
  let #[_, _, function, input, output] := args | return none
  unless output.isAppOfArity `nhds 3 do return none
  let result := output.appArg!
  let presentation ←
    if input.isAppOfArity `nhds 3 then
      pure (some ("point", input.appArg!))
    else if input.isAppOfArity `nhdsWithin 4 then do
      let point := input.getAppArgs[2]!
      let side := input.appArg!
      unless side.isAppOfArity `Set.Ioi 3 || side.isAppOfArity `Set.Iio 3 do return none
      unless ← isDefEq point side.appArg! do return none
      let direction := if side.isAppOfArity `Set.Ioi 3 then "right" else "left"
      pure (some (direction, point))
    else pure none
  let some (kind, point) := presentation | return none
  let text ← #[function, point, result].mapM fun expression =>
    return (← ppExpr expression).pretty
  return some (kind, text)

private def atomicConceptEvidence (expr : Expr) : MetaM (Option Json) := do
  let head := expr.getAppFn.consumeMData
  let some name := head.constName? | return none
  unless knownConcept name && !expr.hasMVar do
    return none
  let env ← getEnv
  let some index := env.getModuleIdxFor? name | return none
  let some moduleName := env.header.moduleNames[index.toNat]? | return none
  unless moduleName.getRoot == `Init || moduleName.getRoot == `Mathlib do
    return none
  let args := expr.getAppArgs
  if name == `Filter.Tendsto then
    if let some (kind, values) ← tendstoPresentation args then
      return some <| Json.mkObj [
        ("id", toJson name.toString), ("module", toJson moduleName.toString),
        ("variant", toJson kind), ("args", toJson values)
      ]
  unless canonicalSetRelation name args do
    return none
  let params := (← getFunInfoNArgs head args.size).paramInfo
  unless params.size == args.size do
    return none
  let mut explicitArgs := #[]
  for (arg, param) in args.zip params do
    if param.isExplicit then
      explicitArgs := explicitArgs.push (← ppExpr arg).pretty
  return some <| Json.mkObj [
    ("id", toJson name.toString), ("module", toJson moduleName.toString),
    ("args", toJson explicitArgs)
  ]

private def logicalEvidence (logic : String) (args : Array Json)
    (binder : Option Json := none) : Json :=
  Json.mkObj <| [("logic", toJson logic), ("args", toJson args)] ++
    (binder.map fun data => [("binder", data)]).getD []

private def quantifiedEvidence (render : Expr → MetaM Json) (logic : String)
    (name : Name) (domain : Expr) (info : BinderInfo) (body : Expr → Expr) : MetaM Json := do
  let name := (← getLCtx).getUnusedName (if name.isAnonymous then `x else name)
  withLocalDecl name info domain fun localVar => do
    let binder := Json.mkObj [
      ("name", toJson (← ppExpr localVar).pretty), ("type", toJson (← ppExpr domain).pretty)
    ]
    return logicalEvidence logic #[← render (body localVar)] (some binder)

private def conceptEvidenceAt : Nat → Expr → MetaM (Option Json)
  | 0, expr => atomicConceptEvidence expr
  | depth + 1, expr => do
    if expr.hasMVar then
      return none
    let render := fun part => do
      let part := (← instantiateMVars part).consumeMData
      let evidence ← conceptEvidenceAt depth part
      return Json.mkObj <| [("text", toJson (← ppExpr part).pretty)] ++
        (evidence.map fun data => [("concept", data)]).getD []
    if let .forallE name domain body info := expr then
      unless ← isProp expr do
        return none
      if !body.hasLooseBVars && (← isProp domain) then
        return some <| logicalEvidence "implies" #[← render domain, ← render body]
      return some (← quantifiedEvidence render "forall" name domain info body.instantiate1)
    match expr.getAppFn.constName?, expr.getAppArgs with
    | some ``Exists, #[_, .lam name domain body info] =>
      return some (← quantifiedEvidence render "exists" name domain info body.instantiate1)
    | some ``Exists, #[domain, predicate] =>
      return some (← quantifiedEvidence render "exists" `x domain .default (mkApp predicate))
    | some ``And, #[lhs, rhs] =>
      return some <| logicalEvidence "and" #[← render lhs, ← render rhs]
    | some ``Or, #[lhs, rhs] =>
      return some <| logicalEvidence "or" #[← render lhs, ← render rhs]
    | some ``Iff, #[lhs, rhs] =>
      return some <| logicalEvidence "iff" #[← render lhs, ← render rhs]
    | some ``Not, #[claim] =>
      return some <| logicalEvidence "not" #[← render claim]
    | _, _ => atomicConceptEvidence expr

/-- Read a bounded logical tree without unfolding definitions or guessing from pretty-printed text. -/
private def conceptEvidence (expr : Expr) : MetaM (Option Json) := do
  try
    conceptEvidenceAt 7 (← instantiateMVars expr).consumeMData
  catch _ =>
    return none

private def conceptField (name : String) (expr : Expr) : MetaM (List (String × Json)) := do
  return ((← conceptEvidence expr).map fun concept => [(name, concept)]).getD []

private def binderEvidence (decl : LocalDecl) : MetaM Json := do
  let type ← instantiateMVars decl.type
  let value? := decl.value?
  let kind ←
    if value?.isSome then pure "definition"
    else if decl.binderInfo.isInstImplicit then pure "instance"
    else if ← isProp type then pure "assumption"
    else pure "variable"
  let fields := [
    ("name", toJson decl.userName.toString), ("type", toJson (← ppExpr type).pretty),
    ("kind", toJson kind)
  ]
  let valueFields ← value?.mapM fun value => do
    return [("value", toJson (← ppExpr (← instantiateMVars value)).pretty)]
  let concept? ← conceptEvidence type
  let setFields ← if concept?.isSome && type.isAppOfArity `Set 1 then
    pure [("setElementType", toJson (← ppExpr type.appArg!).pretty)]
  else pure []
  let conceptFields := (concept?.map fun concept => [("concept", concept)]).getD []
  return Json.mkObj <| fields ++ valueFields.getD [] ++ setFields ++ conceptFields

private def isIntro (kind : Name) : Bool :=
  kind == ``Parser.Tactic.intro || kind == ``Parser.Tactic.intros

private def visibleBinder (decl : LocalDecl) : Bool :=
  !decl.isImplementationDetail && (!decl.isLet true || decl.value?.isSome)

private def introducedBinderEvidence (previous : LocalContext) : MetaM (Array Json) := do
  let mut binders := #[]
  for decl in ← getLCtx do
    if visibleBinder decl && (previous.find? decl.fvarId).isNone then
      binders := binders.push (← binderEvidence decl)
  return binders

private def introEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Array Json) := do
  unless isIntro tactic.stx.getKind do
    return #[]
  let some before := tactic.goalsBefore.head? | return #[]
  let some after := tactic.goalsAfter.head? | return #[]
  if tactic.goalsBefore.contains after then
    return #[]
  let some initial := tactic.mctxBefore.findDecl? before | return #[]
  let some result := tactic.mctxAfter.findDecl? after | return #[]
  { ctx with mctx := tactic.mctxAfter }.runMetaM result.lctx <|
    withLCtx result.lctx result.localInstances (introducedBinderEvidence initial.lctx)

/-- Report fresh goals that actually occur in the selected goal's assignment after case analysis. -/
private def goalTransitionEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Array Json) := do
  let kind := tactic.stx.getKind
  unless kind == ``Parser.Tactic.cases || kind == ``Parser.Tactic.rcases ||
      kind == ``Parser.Tactic.obtain do
    return #[]
  let some before := tactic.goalsBefore.head? | return #[]
  let some initial := tactic.mctxBefore.findDecl? before | return #[]
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? before | return #[]
  { ctx with mctx := tactic.mctxAfter }.runMetaM initial.lctx <|
    withLCtx initial.lctx initial.localInstances do
      try
        let resultingGoals ← getMVars assignment
        let mut transitions := #[]
        for goal in tactic.goalsAfter do
          if !resultingGoals.contains goal || tactic.goalsBefore.contains goal then
            continue
          let result ← goal.getDecl
          let transition ← withLCtx result.lctx result.localInstances do
            let conclusion ← instantiateMVars result.type
            let introduced ← introducedBinderEvidence initial.lctx
            let mut removed := #[]
            for decl in initial.lctx do
              if visibleBinder decl && (result.lctx.find? decl.fvarId).isNone then
                removed := removed.push decl.userName.toString
            return Json.mkObj <| [
              ("conclusion", toJson (← ppExpr conclusion).pretty),
              ("introducedBinders", toJson introduced), ("removedBinders", toJson removed)
            ] ++ (← conceptField "concept" conclusion)
          transitions := transitions.push transition
        return transitions
      catch _ =>
        return #[]

private def localFacts (ctx : ContextInfo) (mctx : MetavarContext)
    (goals : List MVarId) : IO (Array FVarId) :=
  { ctx with mctx }.runMetaM {} do
    let mut facts := #[]
    for goal in goals do
      let some decl := mctx.findDecl? goal | continue
      let visibleFacts ← withLCtx decl.lctx decl.localInstances do
        decl.lctx.getFVarIds.filterM fun (id : FVarId) => do
          let localDecl ← id.getDecl
          return !localDecl.isImplementationDetail && (← isProp localDecl.type)
      for id in visibleFacts do
        unless facts.contains id do
          facts := facts.push id
    return facts

private def factClaim (ctx : ContextInfo) (mctx : MetavarContext)
    (goals : List MVarId) (fact : FVarId) : IO String :=
  { ctx with mctx }.runMetaM {} do
    for goal in goals do
      let some decl := mctx.findDecl? goal | continue
      if let some localDecl := decl.lctx.find? fact then
        return ← withLCtx decl.lctx decl.localInstances do
          return (← ppExpr localDecl.type).pretty
    throwError "proof trace could not render an introduced local fact"

/-- Only report references in newly assigned proof expressions, in the original local context. -/
private def usedFacts (tactic : TacticInfo) (visible : Array FVarId) : Array FVarId := Id.run do
  let mut used : CollectFVars.State := {}
  for goal in tactic.goalsBefore do
    if (tactic.mctxBefore.getExprAssignmentCore? goal).isNone then
      if let some proof := tactic.mctxAfter.getExprAssignmentCore? goal then
        used := collectFVars used proof
  return visible.filter used.fvarSet.contains

/-- Report the applied rule and its proof-valued arguments from a Lean proof expression. -/
private def proofInference (assignment conclusion : Expr)
    (goalsAfter : List MVarId) (omitTypeclassPremises : Bool := false) :
    MetaM (Option Json) := do
  let proof := (← instantiateMVars assignment).consumeMData
  let args := proof.getAppArgs
  let unresolved ← getMVars proof
  let (rule, ruleKind, assumption, ruleFields) ←
    match proof.getAppFn.consumeMData with
    | .fvar id => do
      let localDecl ← id.getDecl
      let ruleType := (← instantiateMVars localDecl.type).consumeMData
      let isClaim ← isProp ruleType
      let assumption := args.isEmpty && isClaim
      let claimFields ← if isClaim then
        pure <| [("ruleClaim", toJson (← ppExpr ruleType).pretty)] ++
          (← conceptField "ruleClaimConcept" ruleType)
      else pure []
      let injectiveFields ←
        if !args.isEmpty && ruleType.isAppOfArity ``Function.Injective 3 then
          pure [("injectiveFunction", toJson (← ppExpr ruleType.appArg!).pretty)]
        else pure []
      pure (localDecl.userName.toString, "local", assumption, claimFields ++ injectiveFields)
    | .const name _ => do
      let env ← getEnv
      let ruleDoc? ← findDocString? env name
      let originFields := match env.getModuleIdxFor? name with
        | some idx =>
          [("ruleOrigin", toJson "imported")] ++
            (env.header.moduleNames[idx.toNat]?.map fun moduleName =>
              [("ruleModule", toJson moduleName.toString)]).getD []
        | none =>
          -- The frontend gives this source a synthetic module name. Report the input origin
          -- without presenting that name as an importable module.
          if (env.find? name).isSome then [("ruleOrigin", toJson "input")] else []
      let docFields := (ruleDoc?.map fun doc => [("ruleDoc", toJson doc)]).getD []
      pure (name.toString, "declaration", false, originFields ++ docFields)
    | _ => return none
  let mut premises := #[]
  let mut premiseConcepts := #[]
  let mut premiseGoals := #[]
  let mut closedPremiseTypes := true
  let scopeIds := (← getLCtx).getFVarIds
  for arg in args do
    let type ← instantiateMVars (← inferType arg)
    if (← isProp type) && (!omitTypeclassPremises || (← isClass? type).isNone) then
      premises := premises.push (← ppExpr type).pretty
      premiseConcepts := premiseConcepts.push (← conceptEvidence type)
      closedPremiseTypes := closedPremiseTypes && !type.hasMVar
      if let .mvar premiseGoal := arg.consumeMData then
        if !type.hasMVar && goalsAfter.contains premiseGoal && !(← premiseGoal.isDelayedAssigned) then
          let premiseDecl ← premiseGoal.getDecl
          if premiseDecl.lctx.getFVarIds == scopeIds then
            premiseGoals := premiseGoals.push premiseGoal
  let conclusionType ← instantiateMVars conclusion
  let conclusion ← ppExpr conclusionType
  let conclusionFields ← conceptField "conclusionConcept" conclusionType
  let premiseFields := if premiseConcepts.any Option.isSome then
    [("premiseConcepts", toJson premiseConcepts)]
  else []
  let complete := closedPremiseTypes && !proof.hasMVar && !conclusionType.hasMVar
  -- A hidden witness, metavariable under a proof argument, or universe constraint can
  -- invalidate a conditional reading of the displayed propositions alone.
  let premisesSuffice := closedPremiseTypes && !proof.hasLevelMVar &&
    !conclusionType.hasMVar && unresolved.all premiseGoals.contains
  return some <| Json.mkObj <| [
    ("rule", toJson rule), ("conclusion", toJson conclusion.pretty),
    ("ruleKind", toJson ruleKind), ("premises", toJson premises),
    ("assumption", toJson assumption), ("complete", toJson complete),
    ("premisesSuffice", toJson premisesSuffice)
  ] ++ ruleFields ++ conclusionFields ++ premiseFields

private abbrev SimpTraceMessages := Std.HashMap (Nat × Nat) (Array MessageData)

private partial def simpTraceGroup? : MessageData → Option (Array MessageData)
  | .withNamingContext _ msg | .withContext _ msg => simpTraceGroup? msg
  | .tagged `trace (.trace data _ entries) =>
    if data.cls.isAnonymous then some entries else none
  | _ => none

private partial def simpCompletion? : MessageData → Bool
  | .withNamingContext _ msg | .withContext _ msg => simpCompletion? msg
  | .compose (.ofFormatWithInfos leadText) (.ofLazy ..) => leadText.fmt.pretty == "Try this: "
  | _ => false

private def simpTraceMessages (messages : MessageLog) (input : Parser.InputContext)
    (proofSpan : Syntax.Range) : SimpTraceMessages := Id.run do
  let mut places : SimpTraceMessages := {}
  for msg in messages.toList do
    if msg.fileName != input.fileName || msg.severity != .information then
      continue
    let some endPos := msg.endPos | continue
    let start := input.fileMap.ofPosition msg.pos
    let stop := input.fileMap.ofPosition endPos
    if start < proofSpan.start || proofSpan.stop < stop then
      continue
    if (simpTraceGroup? msg.data).isNone && !simpCompletion? msg.data then
      continue
    let key := (start.byteIdx, stop.byteIdx)
    places := places.insert key ((places.getD key #[]).push msg.data)
  return places

private partial def simpRuleFormat (ctx : Option MessageDataContext) : MessageData →
    IO (Option FormatWithInfos)
  | .compose (.ofFormatWithInfos _) tail => simpRuleFormat ctx tail
  | .ofLazy f _ => do
    let naming : NamingContext := { currNamespace := .anonymous, openDecls := [] }
    let data ← f (ctx.map (MessageData.mkPPContext naming))
    let some (.ofFormatWithInfos formatted) := data.get? MessageData | return none
    return some formatted
  | _ => return none

private def simpRuleRef (ctx : MessageDataContext) (origin : MessageData) :
    IO (Option (String × String × Option String)) := do
  let some formatted ← simpRuleFormat (some ctx) origin | return none
  if let [(_, .ofTermInfo term)] := formatted.infos.toList then
    if let .const name _ := term.expr.consumeMData then
      let owner := ctx.env.getModuleIdxFor? name >>= (ctx.env.header.moduleNames[·.toNat]?)
      return some (name.toString, "declaration", owner.map Name.toString)
  -- The pretty printer hides annotations for proof fvars. Without its formatting
  -- context, the native expression printer gives the fvar's actual internal ID.
  let some raw ← simpRuleFormat none origin | return none
  if let some id := ctx.lctx.getFVarIds.find? (fun id => (toString (mkFVar id)) == raw.fmt.pretty) then
    if let some decl := ctx.lctx.find? id then
      return some (decl.userName.toString, "local", none)
  -- Explicit simp arguments can be printed as syntax by Lean. Keep the written
  -- argument as a label without assigning it a declaration or library identity.
  unless raw.fmt.pretty.startsWith "(Tactic.simpLemma " do return none
  let label := formatted.fmt.pretty
  let label := if label.startsWith "↓ " then (label.drop 2).toString else label
  let label := if label.startsWith "← " then (label.drop 2).toString else label
  unless !label.isEmpty do return none
  return some (label, "argument", none)

private partial def simpLocalArgNames (tactic : Syntax) (tree : InfoTree) :
    List String :=
  match tree with
  | .hole _ => []
  | .context _ child => simpLocalArgNames tactic child
  | .node info children =>
    let found := match info with
      | .ofTermInfo term =>
        if term.stx.isIdent && term.expr.isFVar &&
            (tactic[4][1].getArgs.any fun arg => arg.isOfKind ``Parser.Tactic.simpLemma &&
              arg[2].getRange? == term.stx.getRange? && arg[2].isIdent &&
              arg[2].getId == term.stx.getId) then
          [term.stx.getId.toString]
        else []
      | _ => []
    found ++ children.toList.flatMap (simpLocalArgNames tactic)

private def simpRewriteEvent (localArgs : List String) (msg : MessageData) : IO (Option Json) := do
  -- Match the successful rewrite's message constructor layout. A single-line diagnostic,
  -- including a permutation or unassigned metavariable rejection, does not have this shape.
  let .withContext ctx
      (.compose (.compose (.compose leadText (.nest 2 before)) arrow) (.nest 2 after)) := msg
    | return none
  unless ctx.opts.getBool `trace.Meta.Tactic.simp.discharge false &&
      (← arrow.toString).trimAscii.toString == "==>" do
    return none
  let .compose (.compose (.compose origin priority) perm) colon := leadText | return none
  unless (← colon.toString) == ":" && ((← priority.toString).startsWith ":") &&
      ["", ":perm"].contains (← perm.toString) do
    return none
  let some (rule, kind, owner) ← simpRuleRef ctx origin | return none
  let kind := if kind == "argument" && localArgs.contains rule then "local" else kind
  let name := (← (MessageData.withContext ctx origin).toString)
  let direction := if name.startsWith "← " || name.startsWith "↓ ← " then "backward" else "forward"
  let before := (← (MessageData.withContext ctx before).toString).trimAscii.toString
  let after := (← (MessageData.withContext ctx after).toString).trimAscii.toString
  unless !before.isEmpty && !after.isEmpty do
    return none
  return some <| Json.mkObj <| [
    ("rule", toJson rule), ("ruleKind", toJson kind), ("before", toJson before),
    ("after", toJson after), ("direction", toJson direction)
  ] ++ (owner.map fun module => [("ruleModule", toJson module)]).getD []

private partial def simpTraceEntry : MessageData → MessageData
  | .withContext _ msg | .withNamingContext _ msg => simpTraceEntry msg
  | msg => msg

private partial def isSimpPermutationRejection : MessageData → Bool
  | .compose lhs rhs =>
    isSimpPermutationRejection lhs || isSimpPermutationRejection rhs
  | .ofFormatWithInfos atom => atom.fmt.pretty == ", perm rejected "
  | _ => false

private def simpTarget (tactic : TacticInfo) :
    Option (Option String) := do
  let before ← tactic.goalsBefore.head?
  let previous ← tactic.mctxBefore.findDecl? before
  guard ((tactic.mctxBefore.getExprAssignmentCore? before).isNone &&
    (tactic.mctxAfter.getExprAssignmentCore? before).isSome)
  let .targets hypotheses target := Tactic.expandOptLocation tactic.stx[5] | none
  if target && hypotheses.isEmpty then
    return none
  let #[hypothesis] := hypotheses | none
  guard (!target && hypothesis.isIdent)
  let name := hypothesis.getId
  let old ← previous.lctx.findFromUserName? name
  let after ← tactic.goalsAfter.head?
  let next ← tactic.mctxAfter.findDecl? after
  let new ← next.lctx.findFromUserName? name
  guard (before != after && previous.type == next.type && old.type != new.type)
  return some name.toString

private def observedSimpRewrites (source : String) (messages : SimpTraceMessages)
    (tactic : TacticInfo) (tree : InfoTree) (span : Syntax.Range) : IO (Option Json) := do
  unless tactic.stx.isOfKind ``Parser.Tactic.simp &&
      tactic.elaborator == ``Elab.Tactic.evalSimp &&
      tactic.stx[2].isNone do
    return none
  let some location := simpTarget tactic | return none
  let some keyword := sourceSpan source tactic.stx[0] | return none
  let markers := (messages.getD (keyword.start.byteIdx, keyword.stop.byteIdx) #[]).filter
    simpCompletion?
  -- A success marker covers one execution, so reject reused source positions.
  unless markers.size == 1 do
    return none
  let #[entries] := (messages.getD (span.start.byteIdx, span.stop.byteIdx) #[]).filterMap
    simpTraceGroup? | return none
  if entries.size > 128 then
    return none
  let localArgs := simpLocalArgNames tactic.stx tree
  let mut events := #[]
  for entry in entries do
    let .trace data msg nested := simpTraceEntry entry | return none
    if data.cls == `Meta.Tactic.simp.discharge then
      -- These rewrites are about a rule's side condition, not the selected goal.
      continue
    unless data.cls == `Meta.Tactic.simp.rewrite && nested.isEmpty do
      continue
    if let some event ← simpRewriteEvent localArgs msg then
      events := events.push event
    else
      let .withContext _ content := msg | return none
      -- A final metavariable check can reject a rewrite even after logging its result.
      -- Unknown formats (including unfolded definitions) also leave this trace ambiguous.
      if !isSimpPermutationRejection content then
        return none
  if events.isEmpty then
    return none
  return some <| Json.mkObj <| [
    ("source", toJson "lean-elaboration"), ("events", toJson events), ("complete", toJson false)
  ] ++ (location.map fun name => [("location", toJson name)]).getD []

/-- The equality certificate records the rewrites used by the kernel proof, even if
    log messages from repeated executions occupy the same source span. -/
private def simpCertificateSteps (side : String) : Nat → Expr → Bool →
    MetaM (Option (Array Json))
  | 0, _, _ => pure none
  | fuel + 1, proof, reversed => do
    let proof := proof.headBeta.consumeMData
    let claim := (← instantiateMVars (← inferType proof)).consumeMData
    let args := proof.getAppArgs
    let some (left, right, relation) :=
      if claim.isAppOfArity ``Eq 3 then some (claim.getAppArgs[1]!, claim.getAppArgs[2]!, "eq")
      else if claim.isAppOfArity ``Iff 2 then
        some (claim.getAppArgs[0]!, claim.getAppArgs[1]!, "iff")
      else none | return none
    let rule := proof.getAppFn.constName?
    if rule == some ``Eq.refl || rule == some ``Iff.rfl then
      return some #[]
    if rule == some ``Eq.symm || rule == some ``Iff.symm then
      let some child := args.back? | return none
      return ← simpCertificateSteps side fuel child (!reversed)
    if rule == some ``Eq.trans || rule == some ``Iff.trans || rule == some ``congr then
      let some first := args[args.size - 2]? | return none
      let some second := args.back? | return none
      let some left ← simpCertificateSteps side fuel first reversed | return none
      let some right ← simpCertificateSteps side fuel second reversed | return none
      if left.size + right.size > 64 then return none
      return some (if reversed then right ++ left else left ++ right)
    if rule == some ``congrArg || rule == some ``propext || rule == some ``id then
      let some child := args.back? | return none
      return ← simpCertificateSteps side fuel child reversed
    if rule == some ``congrFun || rule == some ``congrFun' then
      let some child := args[args.size - 2]? | return none
      return ← simpCertificateSteps side fuel child reversed
    let (ruleName, ruleKind) ← match proof.getAppFn with
      | .fvar id => do
        let decl ← id.getDecl
        pure (decl.userName.toString, "local")
      | .const name _ =>
        pure (name.toString, "declaration")
      | _ => return none
    let params ← getFunInfoNArgs proof.getAppFn args.size
    let mut premises := #[]
    for i in [:args.size] do
      let arg := args[i]!
      if params.paramInfo[i]?.any (·.isInstImplicit) || arg.isAppOfArity ``Eq.refl 2 then
        continue
      let t ← inferType arg
      if ← isProp t then
        premises := premises.push (toJson (← ppExpr t).pretty)
    let references := (collectFVars {} proof).fvarSet
    let mut hypotheses := #[]
    for decl in ← getLCtx do
      if references.contains decl.fvarId && !decl.isImplementationDetail && (← isProp decl.type) then
        hypotheses := hypotheses.push <| Json.mkObj [
          ("name", toJson decl.userName.toString), ("type", toJson (← ppExpr decl.type).pretty)
        ]
    let (left, right) := if reversed then (right, left) else (left, right)
    let env ← getEnv
    let owner := rule.bind fun name =>
      (env.getModuleIdxFor? name).bind fun index => env.header.moduleNames[index.toNat]?
    return some #[Json.mkObj ([
      ("before", toJson (← ppExpr left).pretty), ("after", toJson (← ppExpr right).pretty),
      ("rule", toJson ruleName), ("ruleKind", toJson ruleKind), ("relation", toJson relation),
      ("side", toJson side), ("direction", toJson (if reversed then "backward" else "forward")),
      ("premises", toJson premises), ("hypotheses", toJson hypotheses)
    ] ++ (owner.map fun name => [("ruleModule", toJson name.toString)]).getD [])]

private def simpCertificateFields (certificates : List (String × Expr)) :
    MetaM (List (String × Json)) := do
  let mut steps := #[]
  for (side, proof) in certificates do
    let some part ← simpCertificateSteps side 32 proof false | return []
    steps := steps ++ part
    if steps.size > 64 then return []
  return [("certificateSteps", toJson steps), ("complete", toJson true)]

/-- A simp certificate can expose a goal equality without retaining the rewrite history. -/
private def certifiedSimpEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Option Json) := do
  unless tactic.stx.getKind == ``Parser.Tactic.simp do
    return none
  let some before := tactic.goalsBefore.head? | return none
  let some target := tactic.mctxBefore.findDecl? before | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? before | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let proof := (← instantiateMVars assignment).consumeMData
        let original := (← instantiateMVars target.type).consumeMData
        let selected : Option (Expr × Expr × Bool) ←
          match proof.getAppFn.constName?, proof.getAppArgs with
          | some ``of_eq_true, #[claim, equality] =>
            if claim.consumeMData == original then
              pure (some (equality, mkConst ``True, true))
            else pure none
          | some ``Eq.mpr, #[claim, remaining, equality, result] => do
            if claim.consumeMData != original then
              pure none
            else
              let .mvar next := result.consumeMData | pure none
              let some nextDecl := tactic.mctxAfter.findDecl? next | pure none
              if !tactic.goalsAfter.contains next || tactic.goalsBefore.contains next ||
                  nextDecl.lctx.getFVarIds != target.lctx.getFVarIds then
                pure none
              else
                pure (some (equality, remaining, false))
          | _, _ => pure none
        let some (certificate, remaining, closed) := selected | return none
        let equality ← instantiateMVars (← inferType certificate)
        unless equality.isAppOfArity ``Eq 3 && !equality.hasMVar && !certificate.hasMVar do
          return none
        let #[_, lhs, rhs] := equality.getAppArgs | return none
        unless lhs.consumeMData == original && rhs.consumeMData == remaining.consumeMData &&
            original != remaining.consumeMData do
          return none
        let env ← getEnv
        let plumbing := [``Eq.trans, ``Eq.symm, ``congrArg, ``congrFun, ``congrFun',
          ``congr, ``Eq.mpr, ``Eq.mp]
        let names : Array Name := certificate.getUsedConstants.filter fun name =>
          !plumbing.contains name && Lean.wasOriginallyTheorem env name
        let references := (names.map Name.toString).qsort (fun lhs rhs => decide (lhs < rhs))
        return some <| Json.mkObj <| [
          ("before", toJson (← ppExpr original).pretty),
          ("after", toJson (← ppExpr remaining).pretty),
          ("closesGoal", toJson closed),
          ("certificateLemmas", toJson (references.extract 0 8)),
          ("certificateLemmasTruncated", toJson (decide (references.size > 8)))
        ] ++ (← conceptField "beforeConcept" original) ++ (← conceptField "afterConcept" remaining) ++
          (← simpCertificateFields [("goal", certificate)])
      catch _ =>
        return none

private def positivityPremiseCount : Name → Option Nat
  | `Mathlib.Meta.Positivity.pos_of_isNat | `Nat.cast_nonneg' | `Nat.cast_nonneg |
      `abs_nonneg | `zero_le_one | `zero_lt_one => some 0
  | `inv_pos_of_pos | `le_of_lt => some 1
  | `div_pos | `mul_pos | `add_pos | `add_pos' | `add_nonneg |
      `add_pos_of_pos_of_nonneg | `Right.add_pos_of_nonneg_of_pos => some 2
  | _ => none

/-- Follow only known ordered-arithmetic rules in the assigned proof. Instance arguments
    and numeral certificates are Lean evidence, not extra mathematical hypotheses. -/
private def positivityProof : Nat → Expr → MetaM (Option Json)
  | 0, _ => pure none
  | fuel + 1, proof => do
    let proof := (← instantiateMVars proof).consumeMData
    if proof.hasMVar || proof.hasLevelMVar || proof.hasLooseBVars then
      return none
    let claim ← instantiateMVars (← inferType proof)
    unless !claim.hasMVar && (← isProp claim) do return none
    let conclusion := ("conclusion", toJson (← ppExpr claim).pretty)
    if let .fvar id := proof then
      let decl ← id.getDecl
      if decl.isImplementationDetail then return none
      return some <| Json.mkObj [
        conclusion, ("rule", toJson decl.userName.toString), ("ruleKind", toJson "local"),
        ("premises", toJson (#[] : Array Json)), ("complete", toJson true)
      ]
    let some rule := proof.getAppFn.constName? | return none
    let some count := positivityPremiseCount rule | return none
    let env ← getEnv
    let some owner := env.getModuleIdxFor? rule | return none
    let some moduleName := env.header.moduleNames[owner.toNat]? | return none
    unless moduleName.getRoot == `Mathlib || moduleName.getRoot == `Init do return none
    let args := proof.getAppArgs
    unless count <= args.size do return none
    let numeral : Option Nat := if rule == `Mathlib.Meta.Positivity.pos_of_isNat then
      match args[2]? with
      | some (Expr.lit (Literal.natVal n)) => if n > 0 then some n else none
      | _ => none
    else none
    if rule == `Mathlib.Meta.Positivity.pos_of_isNat && numeral.isNone then return none
    let mut premises := #[]
    for premise in args.extract (args.size - count) args.size do
      let some evidence ← positivityProof fuel premise | return none
      premises := premises.push evidence
    return some <| Json.mkObj ([
      conclusion, ("rule", toJson rule.toString), ("ruleKind", toJson "declaration"),
      ("ruleModule", toJson moduleName.toString), ("premises", toJson premises),
      ("complete", toJson true)
    ] ++ (numeral.map fun n => [("numeral", toJson n)]).getD [])

private def positivityEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Option Json) := do
  unless tactic.stx.getKind == `Mathlib.Tactic.Positivity.positivity do return none
  let some before := tactic.goalsBefore.head? | return none
  if (tactic.mctxBefore.getExprAssignmentCore? before).isSome then return none
  let some target := tactic.mctxBefore.findDecl? before | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? before | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let proof ← instantiateMVars assignment
        unless !proof.hasMVar && (← isDefEq (← inferType proof) target.type) do return none
        positivityProof 6 proof
      catch _ =>
        return none

private partial def simpaUsingTerms (source : String) (span : Syntax.Range) (tree : InfoTree) :
    Array Expr :=
  match tree with
  | .hole _ => #[]
  | .context _ inner => simpaUsingTerms source span inner
  | .node info children =>
    let here := match info with
      | .ofTermInfo term =>
        if !term.isBinder && sourceSpan source term.stx == some span then #[term.expr] else #[]
      | _ => #[]
    children.foldl (fun terms child => terms ++ simpaUsingTerms source span child) here

private def simpaCast? (rule : Name) (proof : Expr) : Option (Expr × Expr) := do
  guard (proof.isAppOfArity rule 4)
  let #[_, _, certificate, premise] := proof.getAppArgs | none
  return (premise.consumeMData, certificate)

private def simpaCertificateReferences (certificates : List Expr) :
    MetaM (Array String × Array String) := do
  let env ← getEnv
  let plumbing := [``Eq.trans, ``Eq.symm, ``congrArg, ``congrFun, ``congrFun',
    ``congr, ``Eq.mpr, ``Eq.mp, ``propext]
  let mut lemmas := #[]
  let mut hypotheses := #[]
  let lctx ← getLCtx
  for certificate in certificates do
    for name in certificate.getUsedConstants do
      if !plumbing.contains name && !isInstanceCore env name && Lean.wasOriginallyTheorem env name then
        lemmas := lemmas.push name.toString
    let references := collectFVars {} certificate
    for id in lctx.getFVarIds do
      if references.fvarSet.contains id then
        if let some decl := lctx.find? id then
          if !decl.isImplementationDetail && (← isProp decl.type) then
            hypotheses := hypotheses.push decl.userName.toString
  return (lemmas.toList.eraseDups.toArray.qsort (· < ·), hypotheses.toList.eraseDups.toArray)

/-- Link an explicit `using` term to the actual equality transports in the assigned proof. -/
private def certifiedSimpaEvidence (source : String) (ctx : ContextInfo)
    (tactic : TacticInfo) (tree : InfoTree) : IO (Option Json) := do
  unless tactic.stx.isOfKind ``Parser.Tactic.simpa &&
      tactic.elaborator == `Lean.Elab.Tactic.Simpa.evalSimpa && !tactic.stx[3][4].isNone do
    return none
  let some span := sourceSpan source tactic.stx[3][4][1] | return none
  let some before := tactic.goalsBefore.head? | return none
  let some target := tactic.mctxBefore.findDecl? before | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? before | return none
  if (tactic.mctxBefore.getExprAssignmentCore? before).isSome then return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let proof := (← instantiateMVars assignment).consumeMData
        let goal ← instantiateMVars target.type
        unless !proof.hasMVar && !goal.hasMVar && (← isProp goal) &&
            (← isDefEq (← inferType proof) goal) do
          return none
        let terms ← (simpaUsingTerms source span tree).mapM fun term =>
          return (← instantiateMVars term).consumeMData
        let outer? := simpaCast? ``Eq.mpr proof
        let commonProof := outer?.map Prod.fst |>.getD proof
        let inner? := simpaCast? ``Eq.mp commonProof
        let usingProof := inner?.map Prod.fst |>.getD commonProof
        -- Match proof identity structurally; defeq alone would accept unrelated proofs by proof irrelevance.
        unless terms.contains usingProof do return none
        let original ← instantiateMVars (← inferType usingProof)
        let common ← instantiateMVars (← inferType commonProof)
        unless !original.hasMVar && !common.hasMVar &&
            (← isProp original) && (← isProp common) do
          return none
        let certificates := [outer?.map Prod.snd, inner?.map Prod.snd].filterMap id
        let (lemmas, hypotheses) ← simpaCertificateReferences certificates
        let sourceFields ← match usingProof with
          | .fvar id =>
            let decl ← id.getDecl
            pure [("sourceHypothesis", toJson decl.userName.toString)]
          | _ =>
            let evidence ← try proofInference usingProof original [] catch _ => pure none
            pure ((evidence.map fun data => [("sourceInference", data)]).getD [])
        return some <| Json.mkObj <| [
          ("source", toJson (← ppExpr original).pretty),
          ("goal", toJson (← ppExpr goal).pretty),
          ("commonForm", toJson (← ppExpr common).pretty),
          ("certificateLemmas", toJson (lemmas.extract 0 8)),
          ("certificateHypotheses", toJson (hypotheses.extract 0 8)),
          ("certificateReferencesTruncated", toJson (lemmas.size > 8 || hypotheses.size > 8))
        ] ++ sourceFields ++ (← conceptField "sourceConcept" original) ++
          (← conceptField "goalConcept" goal) ++ (← conceptField "commonFormConcept" common) ++
          (← simpCertificateFields ([(inner?.map Prod.snd).map (fun p => ("source", p)),
            (outer?.map Prod.snd).map (fun p => ("goal", p))].filterMap id))
      catch _ =>
        return none

private def linarithNatural? (term : Expr) : Option Nat := do
  let term := term.consumeMData
  if let .lit (.natVal value) := term then return value
  guard (term.isAppOfArity ``OfNat.ofNat 3)
  let .lit (.natVal value) := term.getAppArgs[1]!.consumeMData | none
  return value

/-- Read the rules from the linarith verifier, not from the tactic's oracle search. -/
private def linarithRule (rule : Name) : MetaM Bool := do
  let env ← getEnv
  return (env.getModuleIdxFor? rule >>= (env.header.moduleNames[·.toNat]?)) ==
    some `Mathlib.Tactic.Linarith.Lemmas

private def linarithScaleRules : List Name := [
  `Mathlib.Tactic.Linarith.mul_eq, `Mathlib.Tactic.Linarith.mul_nonpos,
  `Mathlib.Tactic.Linarith.mul_neg
]

private def linarithSumRules : List Name := [
  `Mathlib.Tactic.Linarith.eq_of_eq_of_eq, `Mathlib.Tactic.Linarith.le_of_eq_of_le,
  `Mathlib.Tactic.Linarith.lt_of_eq_of_lt, `Mathlib.Tactic.Linarith.le_of_le_of_eq,
  `Mathlib.Tactic.Linarith.add_nonpos, `Mathlib.Tactic.Linarith.add_lt_of_le_of_neg,
  `Mathlib.Tactic.Linarith.lt_of_lt_of_eq, `Mathlib.Tactic.Linarith.add_lt_of_neg_of_le,
  `Mathlib.Tactic.Linarith.add_neg
]

/-- Keep the proof of a generated comparison when it does not come from a named hypothesis. -/
private def linarithComparisonDerivation : Nat → Expr → MetaM (Array Json)
  | 0, _ => pure #[]
  | fuel + 1, proof => do
    let proof := proof.consumeMData
    let some rule := proof.getAppFn.constName? | return #[]
    unless ← isProp (← inferType proof) do return #[]
    let some inference ← proofInference proof (← inferType proof) [] (omitTypeclassPremises := true)
      | return #[]
    unless ← linarithRule rule do return #[inference]
    let mut premises := #[]
    for argument in proof.getAppArgs do
      let type ← inferType argument
      if (← isProp type) && (← isClass? type).isNone then
        premises := premises ++ (← linarithComparisonDerivation fuel argument)
    return premises.push inference

private def linarithComparison (proof : Expr) (assumed : Option FVarId) : MetaM (Option Json) := do
  let proof := proof.consumeMData
  let args := proof.getAppArgs
  let parts ← match proof.getAppFn.constName? with
    | some rule =>
      if linarithScaleRules.contains rule && (← linarithRule rule) then do
        let some sign := args.back? | pure none
        let some comparison := args[args.size - 2]? | pure none
        let signType ← inferType sign
        let_expr LT.lt _ _ zero coefficient := signType | pure none
        let some weight := linarithNatural? coefficient | pure none
        if linarithNatural? zero != some 0 || weight == 0 then pure none
        else pure (some (comparison, weight))
      else pure (some (proof, 1))
    | none => pure (some (proof, 1))
  let some (comparison, coefficient) := parts | return none
  let claim ← inferType comparison
  let rhs ←
    if claim.isAppOfArity ``Eq 3 || claim.isAppOfArity ``LE.le 4 ||
        claim.isAppOfArity ``LT.lt 4 then pure claim.getAppArgs.back?
    else pure none
  let some rhs := rhs | return none
  unless linarithNatural? rhs == some 0 do return none
  let referenced := (collectFVars {} comparison).fvarSet
  let mut hypotheses := #[]
  let lctx ← getLCtx
  for id in lctx.getFVarIds do
    if referenced.contains id && assumed != some id then
      if let some decl := lctx.find? id then
        if !decl.isImplementationDetail && (← isProp decl.type) then
          hypotheses := hypotheses.push <| Json.mkObj [
            ("name", toJson decl.userName.toString), ("type", toJson (← ppExpr decl.type).pretty)
          ]
  let fromAssumption := assumed.any referenced.contains
  let derivation ← if hypotheses.isEmpty && !fromAssumption then
    linarithComparisonDerivation 6 comparison
  else pure #[]
  return some <| Json.mkObj <| [
    ("coefficient", toJson coefficient), ("comparison", toJson (← ppExpr claim).pretty),
    ("hypotheses", toJson hypotheses), ("fromAssumption", toJson fromAssumption)
  ] ++ (if derivation.isEmpty then [] else [("derivation", toJson derivation)])

private def linarithTerms (assumed : Option FVarId) : Nat → Expr → MetaM (Option (Array Json))
  | 0, _ => pure none
  | fuel + 1, proof => do
    let proof := proof.consumeMData
    if let some rule := proof.getAppFn.constName? then
      if linarithSumRules.contains rule && (← linarithRule rule) then
        let args := proof.getAppArgs
        let some left := args[args.size - 2]? | return none
        let some right := args.back? | return none
        let some left ← linarithTerms assumed fuel left | return none
        let some right ← linarithTerms assumed fuel right | return none
        unless left.size + right.size ≤ 32 do return none
        return some (left ++ right)
    return (← linarithComparison proof assumed).map fun term => #[term]

private def linarithContradiction (proof : Expr) (assumed : Option FVarId)
    (assumption : Option String) : MetaM (Option Json) := do
  let rule := `Mathlib.Tactic.Linarith.lt_irrefl
  unless proof.isAppOfArity rule 4 && (← linarithRule rule) do return none
  let some transported := proof.getAppArgs.back? | return none
  unless transported.isAppOfArity ``Eq.mp 4 do return none
  let #[_, _, transport, weightedProof] := transported.getAppArgs | return none
  unless transport.isAppOfArity ``congrArg 6 do return none
  let some normalization := transport.getAppArgs.back? | return none
  let equation ← inferType normalization
  let combination ← inferType weightedProof
  let contradiction ← inferType transported
  let_expr Eq _ normalizedSum zero := equation | return none
  let_expr LT.lt _ _ sum rhs := combination | return none
  let_expr LT.lt _ _ zeroLeft zeroRight := contradiction | return none
  unless linarithNatural? zero == some 0 && linarithNatural? rhs == some 0 &&
      linarithNatural? zeroLeft == some 0 && linarithNatural? zeroRight == some 0 &&
      (← isDefEq normalizedSum sum) do return none
  let some terms ← linarithTerms assumed 32 weightedProof | return none
  return some <| Json.mkObj ([
    ("terms", toJson terms), ("combination", toJson (← ppExpr combination).pretty),
    ("equation", toJson (← ppExpr equation).pretty),
    ("contradiction", toJson (← ppExpr contradiction).pretty)
  ] ++ (assumption.map fun value => [("assumption", toJson value)]).getD [])

private def linarithBranches : Nat → Expr → Option FVarId → Option String →
    MetaM (Option (Array Json))
  | 0, _, _, _ => pure none
  | fuel + 1, prf, assumed, assumption => do
    let proof := prf.consumeMData
    if let .lam name type body info := proof then
      if assumed.isSome || !(← isProp type) then return none
      let name := (← getLCtx).getUnusedName (if name.isAnonymous then `h else name)
      withLocalDecl name info type fun localVar => do
        let label := (← ppExpr type).pretty
        linarithBranches fuel (body.instantiate1 localVar) (some localVar.fvarId!) (some label)
    else
      let some rule := proof.getAppFn.constName? | return none
      let args := proof.getAppArgs
      if rule == `Mathlib.Tactic.Linarith.eq_of_not_lt_of_not_gt then
        unless assumed.isNone && (← linarithRule rule) do return none
        let some left := args[args.size - 2]? | return none
        let some right := args.back? | return none
        let some lhs ← linarithBranches fuel left none none | return none
        let some rhs ← linarithBranches fuel right none none | return none
        unless lhs.size == 1 && rhs.size == 1 do return none
        return some (lhs ++ rhs)
      else if [``False.elim, ``Not.intro, `lt_of_not_ge, `le_of_not_gt].contains rule then
        let some subproof := args.back? | return none
        linarithBranches fuel subproof assumed assumption
      else
        return (← linarithContradiction proof assumed assumption).map fun branch => #[branch]

private def linarithEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Option Json) := do
  unless [`Mathlib.Tactic.linarith, `Mathlib.Tactic.nlinarith].contains tactic.stx.getKind do
    return none
  let some before := tactic.goalsBefore.head? | return none
  if (tactic.mctxBefore.getExprAssignmentCore? before).isSome then return none
  let some target := tactic.mctxBefore.findDecl? before | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? before | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let proof ← instantiateMVars assignment
        let goal ← instantiateMVars target.type
        unless !proof.hasMVar && !goal.hasMVar && (← isDefEq (← inferType proof) goal) do return none
        let some branches ← linarithBranches 8 proof none none | return none
        return some <| Json.mkObj [
          ("goal", toJson (← ppExpr goal).pretty),
          ("branches", toJson branches), ("complete", toJson true)
        ]
      catch _ =>
        return none

/-- Clean a proven common normal form with the normalizer's own display lemmas. -/
private def arithmeticDisplayForm (form : Expr) (rules : List Name × List Name) : MetaM Expr := do
  try
    let env ← getEnv
    let mut theorems : SimpTheorems := {}
    for rule in rules.1 do
      if env.contains rule then theorems ← theorems.addConst rule
    for rule in rules.2 do
      if env.contains rule then theorems ← theorems.addConst rule (post := false)
    let ctx ← Simp.mkContext (simpTheorems := #[theorems]) (congrTheorems := ← getSimpCongrTheorems)
    let (result, _) ← simp form ctx
    let proof ← result.getProof
    let some (_, original, simplified) := (← inferType proof).eq? | return form
    if (← isDefEq original form) && (← isDefEq simplified result.expr) then return result.expr
    return form
  catch _ =>
    return form

private def arithmeticInt? (term : Expr) : MetaM (Option Int) := do
  let term := term.consumeMData
  match term.getAppFn.constName?, term.getAppArgs with
  | some ``Int.ofNat, #[value] => return (← getNatValue? value).map Int.ofNat
  | some ``Int.negOfNat, #[value] => return (← getNatValue? value).map fun n => -Int.ofNat n
  | _, _ => return (← getIntValue? term) <|> (← getNatValue? term).map Int.ofNat

private partial def abelCancellations (proof : Expr) (side : String)
    (depth : Nat := 40) : MetaM (Array Json) := do
  if depth == 0 then return #[]
  let proof := proof.consumeMData
  let args := proof.getAppArgs
  let mut cancellations := #[]
  if proof.getAppFn.isConstOf `Mathlib.Tactic.Abel.term_add_termg then
    if let #[_, _, c₁, atom, _, c₂, _, sum, _, _, _] := args then
      if let (some a, some b, some 0) ← (·, ·, ·) <$> arithmeticInt? c₁
          <*> arithmeticInt? c₂ <*> arithmeticInt? sum then
        if a != 0 && a + b == 0 then
          cancellations := cancellations.push <| Json.mkObj [
            ("side", toJson side), ("term", toJson (← ppExpr atom).pretty),
            ("coefficients", toJson #[a, b])]
  for arg in args do
    if cancellations.size < 16 then
      cancellations := cancellations ++ (← abelCancellations arg side (depth - 1))
  return cancellations.extract 0 16

/-- Follow the local theorem generated by `abel1` to its two checked normalizations. -/
private def certifiedAbelEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Option Json) := do
  unless [`Mathlib.Tactic.Abel.abel, `Mathlib.Tactic.Abel.abel1].contains tactic.stx.getKind do
    return none
  let some before := tactic.goalsBefore.head? | return none
  let some target := tactic.mctxBefore.findDecl? before | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? before | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let assigned := (← instantiateMVars assignment).consumeMData
        let some declaration := assigned.getAppFn.constName? | return none
        let some _ := (← getEnv).find? declaration | return none
        let info ← getConstInfo declaration
        let some value := info.value? (allowOpaque := true) | return none
        let proof := (mkAppN
          (value.instantiateLevelParams info.levelParams assigned.getAppFn.constLevels!)
          assigned.getAppArgs).headBeta.consumeMData
        unless proof.isAppOfArity ``Eq.trans 6 do return none
        let #[_, _, _, _, lhsProof, reversed] := proof.getAppArgs | return none
        unless reversed.isAppOfArity ``Eq.symm 4 do return none
        let rhsProof := reversed.appArg!
        let some (_, lhs, lhsNormal) := (← inferType lhsProof).eq? | return none
        let some (_, rhs, rhsNormal) := (← inferType rhsProof).eq? | return none
        let some (_, goalLhs, goalRhs) := (← instantiateMVars target.type).eq? | return none
        unless (← isDefEq lhs goalLhs) && (← isDefEq rhs goalRhs) &&
            (← isDefEq lhsNormal rhsNormal) do return none
        let common ← arithmeticDisplayForm lhsNormal
          ([`Mathlib.Tactic.Abel.term_eq, `Mathlib.Tactic.Abel.termg_eq, `add_zero,
            `one_nsmul, `one_zsmul, `zsmul_zero, `zero_zsmul], [])
        let cancellations := (← abelCancellations lhsProof "left") ++
          (← abelCancellations rhsProof "right")
        return some <| Json.mkObj [
          ("left", toJson (← ppExpr lhs).pretty), ("right", toJson (← ppExpr rhs).pretty),
          ("commonForm", toJson (← ppExpr common).pretty),
          ("certifiedCommonForm", toJson (← ppExpr lhsNormal).pretty),
          ("cancellations", toJson cancellations.toList.eraseDups),
          ("rule", toJson declaration.toString)
        ]
      catch _ =>
        return none

private def numericValue? (proof : Expr) : MetaM (Option (Expr × Rat)) := do
  let claim ← inferType proof
  if [`Mathlib.Meta.NormNum.IsNat, `Mathlib.Meta.NormNum.IsInt].any
      (claim.isAppOfArity · 4) then
    let #[_, _, expression, rawValue] := claim.getAppArgs | return none
    let some value ← arithmeticInt? rawValue | return none
    return some (expression, mkRat value 1)
  if [`Mathlib.Meta.NormNum.IsNNRat, `Mathlib.Meta.NormNum.IsRat].any
      (claim.isAppOfArity · 5) then
    let #[_, _, expression, rawValue, denominator] := claim.getAppArgs | return none
    let some value ← arithmeticInt? rawValue | return none
    let some den ← getNatValue? denominator | return none
    if den == 0 then return none
    return some (expression, mkRat value den)
  return none

private partial def numericCalculationSteps (proof : Expr) (depth : Nat := 32) : MetaM (Array Json) := do
  if depth == 0 then return #[]
  let proof := proof.consumeMData
  let mut steps := #[]
  for arg in proof.getAppArgs do
    if steps.size < 24 then steps := steps ++ (← numericCalculationSteps arg (depth - 1))
  if let some rule := proof.getAppFn.constName? then
    if [`Mathlib.Meta.NormNum.isNat_add, `Mathlib.Meta.NormNum.isNat_mul,
        `Mathlib.Meta.NormNum.isInt_add, `Mathlib.Meta.NormNum.isInt_sub,
        `Mathlib.Meta.NormNum.isInt_mul, `Mathlib.Meta.NormNum.isInt_neg,
        `Mathlib.Meta.NormNum.isNat_pow, `Mathlib.Meta.NormNum.isInt_pow,
        `Mathlib.Meta.NormNum.isNNRat_add, `Mathlib.Meta.NormNum.isRat_add,
        `Mathlib.Meta.NormNum.isNNRat_mul, `Mathlib.Meta.NormNum.isRat_mul,
        `Mathlib.Meta.NormNum.isNNRat_div, `Mathlib.Meta.NormNum.isRat_div].contains rule then
      if let some (expression, value) ← numericValue? proof then
        let printed := (← ppExpr expression).pretty
        if printed != toString value then
          steps := steps.push <| Json.mkObj [
            ("expression", toJson printed), ("value", toJson (toString value))]
  return steps.extract 0 24

private def numericComparison? (claim : Expr) : Option (Expr × Expr × String × Bool) := do
  let holds := !(claim.isAppOfArity ``Not 1 || claim.isAppOfArity ``Ne 3)
  let comparison := if claim.isAppOfArity ``Not 1 then claim.appArg! else claim
  if let some (_, left, right) := comparison.eq? then return (left, right, "=", holds)
  if comparison.isAppOfArity ``Ne 3 then
    let #[_, left, right] := comparison.getAppArgs | none
    return (left, right, "=", false)
  let #[_, _, left, right] := comparison.getAppArgs | none
  if comparison.getAppFn.isConstOf ``LT.lt then return (left, right, "<", holds)
  if comparison.getAppFn.isConstOf ``LE.le then return (left, right, "≤", holds)
  none


private def negateRelation (relation : String) : String :=
  match relation with
  | "=" => "≠"
  | "<" => "≮"
  | _ => "≰"

private def numericCheck? (proof : Expr) : MetaM (Option (Expr × Expr × String × Json)) := do
  let some (.str ns suffix) := proof.getAppFn.constName? | return none
  unless ns == `Mathlib.Meta.NormNum do return none
  let [kind, operation, result] := suffix.splitOn "_" | return none
  unless ["isNat", "isInt", "isNNRat", "isRat"].contains kind &&
      ["eq", "lt", "le"].contains operation && ["true", "false"].contains result do return none
  let args := proof.getAppArgs
  let offset := if operation == "eq" && result == "true" then 0 else 1
  let some lhsProof := args[args.size - offset - 2]? | return none
  let some rhsProof := args[args.size - offset - 1]? | return none
  let some (lhs, lhsValue) ← numericValue? lhsProof | return none
  let some (rhs, rhsValue) ← numericValue? rhsProof | return none
  let some (left, right, relation, holds) := numericComparison? (← inferType proof) | return none
  unless (← isDefEq lhs left) && (← isDefEq rhs right) do return none
  let computed := match relation with
    | "=" => lhsValue == rhsValue
    | "<" => decide (lhsValue < rhsValue)
    | _ => decide (lhsValue ≤ rhsValue)
  unless holds == computed do return none
  let displayRelation := if holds then relation else negateRelation relation
  let steps := (← numericCalculationSteps lhsProof) ++ (← numericCalculationSteps rhsProof)
  return some (lhs, rhs, displayRelation, Json.mkObj [
    ("left", toJson (← ppExpr lhs).pretty), ("right", toJson (← ppExpr rhs).pretty),
    ("leftValue", toJson (toString lhsValue)), ("rightValue", toJson (toString rhsValue)),
    ("relation", toJson displayRelation), ("calculations", toJson steps.toList.eraseDups),
    ("rule", toJson (Name.str ns suffix).toString)])

private partial def numericChecks (proof : Expr) (depth : Nat := 32) :
    MetaM (Array (Expr × Expr × String × Json)) := do
  if depth == 0 then return #[]
  let proof := proof.consumeMData
  if let some result ← numericCheck? proof then return #[result]
  let mut checks := #[]
  for arg in proof.getAppArgs do
    if checks.size < 16 then checks := checks ++ (← numericChecks arg (depth - 1))
  return checks.extract 0 16

private partial def comparisonGoals (goal : Expr) (depth : Nat := 16) : Array Expr :=
  if depth == 0 then #[goal]
  else
    if goal.isAppOfArity ``And 2 then
      comparisonGoals goal.appFn!.appArg! (depth - 1) ++ comparisonGoals goal.appArg! (depth - 1)
    else #[goal]

private def findNumericCheck (goal : Expr) (negate : Bool)
    (checks : Array (Expr × Expr × String × Json)) : MetaM (Option Json) := do
  let some (lhs, rhs, base, holds) := numericComparison? goal | return none
  let relation := if holds != negate then base else negateRelation base
  for (left, right, r, data) in checks do
    if r == relation && (← isDefEq lhs left) && (← isDefEq rhs right) then return some data
  return none

/-- Reconstruct ground numeric comparisons proved by `norm_num`, including an impossible local
    hypothesis discharged by transporting the real hypothesis to False. -/
private def certifiedNumericEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Option Json) := do
  unless [`Mathlib.Tactic.normNum, `Mathlib.Tactic.normNum1].contains tactic.stx.getKind do return none
  let some before := tactic.goalsBefore.head? | return none
  let some target := tactic.mctxBefore.findDecl? before | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? before | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let proof := (← instantiateMVars assignment).consumeMData
        let goal ← instantiateMVars target.type
        unless !proof.hasMVar && (← isDefEq (← inferType proof) goal) do return none
        if proof.isAppOfArity ``False.elim 2 then
          let contradiction := proof.appArg!.consumeMData
          unless contradiction.isAppOfArity ``Eq.mp 4 do return none
          let #[prop, result, conversion, .fvar h] := contradiction.getAppArgs | return none
          let decl ← h.getDecl
          unless result.isConstOf ``False && (← isDefEq prop decl.type) do return none
          let some check ← findNumericCheck prop true (← numericChecks conversion) | return none
          return some <| Json.mkObj [
            ("checks", toJson #[check]),
            ("contradictionHypothesis", toJson decl.userName.toString)]
        let available ← numericChecks proof
        let mut checks := #[]
        for claim in comparisonGoals goal do
          let some check ← findNumericCheck claim false available | return none
          checks := checks.push check
        if checks.isEmpty then return none
        return some <| Json.mkObj [("checks", toJson checks)]
      catch _ =>
        return none

/-- Find a short, independently checked explanation for a polynomial identity when one of
    the standard algebraic rewrites gives the already-certified common normal form. -/
private def ringDisplayRewrites (side : String) (original normal : Expr) : MetaM (Array Json) := do
  if (← isDefEq original normal) then return #[]
  for rule in [`add_sub_add_right_eq_sub, `add_sub_add_left_eq_sub, `mul_sub, `sub_mul, `mul_add,
      `add_mul, `sub_self, `mul_one, `add_zero] do
    let simplified ← arithmeticDisplayForm original ([rule], [])
    if !(← isDefEq simplified original) && (← isDefEq simplified normal) then
      return #[Json.mkObj [
        ("side", toJson side), ("before", toJson (← ppExpr original).pretty),
        ("after", toJson (← ppExpr simplified).pretty), ("rule", toJson rule.toString)]]
  return #[]

/-- Recognize the paired equality witnesses produced by Mathlib's direct ring normalizer. -/
private def certifiedRingEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Option Json) := do
  unless tactic.stx.getKind == `Mathlib.Tactic.RingNF.ring do
    return none
  let some before := tactic.goalsBefore.head? | return none
  let some target := tactic.mctxBefore.findDecl? before | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? before | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let proof := (← instantiateMVars assignment).consumeMData
        let rule := `Mathlib.Tactic.Ring.of_eq
        unless !proof.hasMVar && proof.getAppFn.constName? == some rule do
          return none
        let env ← getEnv
        let some owner := env.getModuleIdxFor? rule | return none
        unless env.header.moduleNames[owner.toNat]? == some `Mathlib.Tactic.Ring.Basic do
          return none
        let #[_, lhs, rhs, common, leftProof, rightProof] := proof.getAppArgs | return none
        let original ← instantiateMVars target.type
        unless !original.hasMVar && (← isDefEq (← inferType proof) original) do
          return none
        let some (leftType, leftStart, leftEnd) := (← inferType leftProof).eq? | return none
        let some (rightType, rightStart, rightEnd) := (← inferType rightProof).eq? | return none
        unless (← isDefEq leftType rightType) && (← isDefEq leftStart lhs) &&
            (← isDefEq rightStart rhs) && (← isDefEq leftEnd common) &&
            (← isDefEq rightEnd common) do
          return none
        let display ← arithmeticDisplayForm common
          ([`add_zero, `mul_one, `pow_one, `Mathlib.Tactic.RingNF.mul_neg,
            `Mathlib.Tactic.RingNF.add_neg],
           [`Mathlib.Tactic.RingNF.nat_rawCast_0, `Mathlib.Tactic.RingNF.nat_rawCast_1,
            `Mathlib.Tactic.RingNF.nat_rawCast_2, `Mathlib.Tactic.RingNF.int_rawCast_neg,
            `Mathlib.Tactic.RingNF.nnrat_rawCast, `Mathlib.Tactic.RingNF.rat_rawCast_neg,
            `Mathlib.Tactic.RingNF.add_assoc_rev, `Mathlib.Tactic.RingNF.mul_assoc_rev])
        let rewrites := (← ringDisplayRewrites "left" lhs display) ++
          (← ringDisplayRewrites "right" rhs display)
        return some <| Json.mkObj [
          ("left", toJson (← ppExpr lhs).pretty),
          ("right", toJson (← ppExpr rhs).pretty),
          ("commonForm", toJson (← ppExpr display).pretty),
          ("certifiedCommonForm", toJson (← ppExpr common).pretty),
          ("explanatoryRewrites", toJson rewrites),
          ("rule", toJson rule.toString),
          ("ruleModule", toJson "Mathlib.Tactic.Ring.Basic")
        ]
      catch _ =>
        return none

/-- Read the witness values along the outer existential spine of an assigned proof.
    Skip the left conjunct when following a bounded existential's membership proof. -/
private def leadingExistentialWitnesses (proof : Expr) : Nat → MetaM (Array Json)
  | 0 => pure #[]
  | fuel + 1 => do
    let proof := proof.consumeMData
    match proof.getAppFn.constName?, proof.getAppArgs with
    | some ``Exists.intro, #[type, predicate, value, body] =>
      let type ← instantiateMVars type
      let value ← instantiateMVars value
      if type.hasMVar || type.hasLooseBVars || value.hasMVar || value.hasLooseBVars ||
          (← isProp type) then
        return #[]
      let name := match predicate.consumeMData with
        | .lam name _ _ _ => name.eraseMacroScopes
        | _ => .anonymous
      let witness := Json.mkObj [
        ("name", toJson (if name.isAnonymous then "" else name.toString)),
        ("type", toJson (← ppExpr type).pretty),
        ("value", toJson (← ppExpr value).pretty)
      ]
      return #[witness] ++ (← leadingExistentialWitnesses body fuel)
    | some ``And.intro, #[_, _, _, right] =>
      leadingExistentialWitnesses right fuel
    | _, _ => pure #[]

/-- Keep proof evidence for already discharged propositions beside the witness chain. -/
private def dischargedWitnessInferences (proof conclusion : Expr) : Nat → MetaM (Array Json)
  | 0 => pure #[]
  | fuel + 1 => do
    let proof := proof.consumeMData
    match proof.getAppFn.constName?, proof.getAppArgs with
    | some ``Exists.intro, #[_, predicate, value, body] =>
      dischargedWitnessInferences body (mkApp predicate value).headBeta fuel
    | some ``And.intro, #[leftType, rightType, left, right] =>
      let leftEvidence ← if left.hasMVar || leftType.hasMVar then
        pure none
      else
        proofInference left leftType []
      return (leftEvidence.toArray) ++ (← dischargedWitnessInferences right rightType fuel)
    | _, _ =>
      if proof.hasMVar || conclusion.hasMVar then return #[]
      return (← proofInference proof conclusion []).toArray

private def existentialWitnessEvidence (ctx : ContextInfo) (tactic : TacticInfo) :
    IO (List (String × Json)) := do
  let kind := tactic.stx.getKind
  unless kind == ``Parser.Tactic.refine || kind == ``Parser.Tactic.exact do
    return []
  let some goal := tactic.goalsBefore.head? | return []
  if (tactic.mctxBefore.getExprAssignmentCore? goal).isSome then
    return []
  let some target := tactic.mctxBefore.findDecl? goal | return []
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? goal | return []
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let proof := (← instantiateMVars assignment).consumeMData
        unless proof.isAppOfArity ``Exists.intro 4 do return []
        let witnesses ← leadingExistentialWitnesses proof 16
        if witnesses.isEmpty then return []
        let solved ← dischargedWitnessInferences proof target.type 16
        let related ← getMVars proof
        let mut remaining := #[]
        for pending in tactic.goalsAfter do
          if !related.contains pending || tactic.goalsBefore.contains pending then
            continue
          let pendingDecl ← pending.getDecl
          let description ← withLCtx pendingDecl.lctx pendingDecl.localInstances do
            let conclusion ← instantiateMVars pendingDecl.type
            let text ← ppExpr conclusion
            return Json.mkObj <| [("conclusion", toJson text.pretty)] ++
              (← conceptField "concept" conclusion)
          remaining := remaining.push description
        return [("existentialWitnesses", toJson witnesses), ("witnessGoals", toJson remaining)] ++
          (if solved.isEmpty then [] else [("witnessInferences", toJson solved)])
      catch _ =>
        return []

private def inferenceEvidence (ctx : ContextInfo) (tactic : TacticInfo)
    (inlineFact : Option FVarId) : IO (Option Json) := do
  let kind := tactic.stx.getKind
  let isDirect := kind == ``Parser.Tactic.apply || kind == ``Parser.Tactic.exact
  unless isDirect || inlineFact.isSome do
    return none
  let some goal := tactic.goalsBefore.head? | return none
  if (tactic.mctxBefore.getExprAssignmentCore? goal).isSome then
    return none
  let some target := tactic.mctxBefore.findDecl? goal | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? goal | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        if isDirect then
          return ← proofInference assignment target.type tactic.goalsAfter
        let some fact := inlineFact | return none
        let some next := tactic.goalsAfter.head? | return none
        let some post := tactic.mctxAfter.findDecl? next | return none
        let some decl := post.lctx.find? fact | return none
        -- Lean elaborates a simple `have` to a nondependent let around its continuation.
        let .letE name claim value _ true := assignment.consumeMData | return none
        unless name == decl.userName && (← isDefEq claim decl.type) do
          return none
        return ← proofInference value claim []
      catch _ =>
        -- Contexts containing unresolved elaborator details can still show the goals.
        return none

private structure TacticNode where
  kind : Name
  span : Syntax.Range
  json : Json

private def nodeFields (source : String) (kind : Name) (span : Syntax.Range)
    (goalsBefore goalsAfter : Array String) (children : Array TacticNode) :
    List (String × Json) := [
  ("kind", toJson kind.toString),
  ("syntax", toJson (String.Pos.Raw.extract source span.start span.stop)),
  ("span", spanJson span),
  ("goalsBefore", toJson goalsBefore),
  ("goalsAfter", toJson goalsAfter),
  ("children", toJson (children.map (·.json)))
]

private def rewriteCongruence? (cast : Expr) : Option (Expr × Expr × Expr) := do
  let cast := cast.consumeMData
  let congr := (if cast.isAppOfArity ``id 2 then cast.appArg! else cast).consumeMData
  guard (congr.isAppOfArity ``congrArg 6)
  let congrArgs := congr.getAppArgs
  return (congrArgs[2]!, congrArgs[3]!, congrArgs[5]!)

/-- Follow the cast that Lean's rewrite tactic actually constructed. -/
private def rewriteCast? (proof : Expr) (castKind : Name) :
    Option (Expr × Expr × Expr × Expr × Expr × Expr) := do
  let proof := proof.consumeMData
  guard (proof.isAppOfArity castKind 4)
  let args := proof.getAppArgs
  let (oldTerm, newTerm, equality) ← rewriteCongruence? args[2]!
  return (args[0]!, args[1]!, oldTerm, newTerm, equality, args[3]!)

/-- Read a named rewrite at one hypothesis and the goal from both casts in Lean's proof. -/
private def mixedRewriteEvidence (source : String) (ctx : ContextInfo) (tactic : TacticInfo)
    (decl : MetavarDecl) (assignment : Expr) (hypothesis syntaxRule : Syntax) :
    IO (Array Json × Bool) := do
  unless hypothesis.isIdent && syntaxRule[0].isNone do return (#[], false)
  let some span := sourceSpan source syntaxRule | return (#[], false)
  let root := assignment.consumeMData
  let .mvar continuation := root.getAppFn | return (#[], false)
  unless root.getAppNumArgs == 1 do return (#[], false)
  let some (localBefore, localAfter, localLhs, localRhs, localRule, localProof) :=
    rewriteCast? root.appArg! ``Eq.mp | return (#[], false)
  let .fvar oldId := localProof.consumeMData | return (#[], false)
  let some oldHyp := decl.lctx.find? oldId | return (#[], false)
  unless oldHyp.userName == hypothesis.getId do return (#[], false)
  let some outer := tactic.mctxAfter.getExprAssignmentCore? continuation | return (#[], false)
  let .lam _ _ pending _ := outer.consumeMData | return (#[], false)
  let .mvar pendingId := pending.consumeMData.getAppFn | return (#[], false)
  let some delayed := tactic.mctxAfter.getDelayedMVarAssignmentCore? pendingId | return (#[], false)
  let some goalProof := tactic.mctxAfter.getExprAssignmentCore? delayed.mvarIdPending
    | return (#[], false)
  let goalProof ← { ctx with mctx := tactic.mctxAfter }.runMetaM decl.lctx <|
    delayed.mvarIdPending.withContext (instantiateMVars goalProof)
  let some (goalBefore, goalAfter, goalLhs, goalRhs, goalRule, remaining) :=
    rewriteCast? goalProof ``Eq.mpr | return (#[], false)
  let some ruleName := localRule.consumeMData.getAppFn.constName? | return (#[], false)
  unless goalRule.consumeMData.getAppFn.constName? == some ruleName do return (#[], false)
  let some next := tactic.goalsAfter.head? | return (#[], false)
  let some nextDecl := tactic.mctxAfter.findDecl? next | return (#[], false)
  let some newHyp := nextDecl.lctx.findFromUserName? oldHyp.userName | return (#[], false)
  unless tactic.goalsAfter.length == 1 do return (#[], false)
  let record (before after lhs rhs rule : Expr) (location : Option String) : MetaM (Option Json) := do
    let relation ← instantiateMVars (← inferType rule)
    unless !relation.hasMVar && !rule.hasMVar do return none
    let some inference ← proofInference rule relation [] | return none
    return some <| Json.mkObj ([
      ("span", spanJson span),
      ("before", toJson (← ppExpr lhs).pretty), ("after", toJson (← ppExpr rhs).pretty),
      ("goalBefore", toJson (← ppExpr before).pretty), ("goalAfter", toJson (← ppExpr after).pretty),
      ("relation", toJson (← ppExpr relation).pretty), ("direction", toJson "forward"),
      ("rule", toJson ruleName.toString), ("inference", inference)
    ] ++ (location.map fun name => [("location", toJson name)]).getD [])
  { ctx with mctx := tactic.mctxAfter }.runMetaM decl.lctx do
    try
      let localStep ← withLCtx decl.lctx decl.localInstances do
        unless ← isDefEq oldHyp.type localBefore do return none
        record localBefore localAfter localLhs localRhs localRule (some oldHyp.userName.toString)
      let goalStep ← delayed.mvarIdPending.withContext do
        unless (← isDefEq decl.type goalBefore) &&
            (← isDefEq nextDecl.type goalAfter) && (← isDefEq newHyp.type localAfter) &&
            (← getMVars remaining).contains next do
          return none
        record goalBefore goalAfter goalLhs goalRhs goalRule none
      match localStep, goalStep with
      | some l, some g => return (#[l, g], false)
      | _, _ => return (#[], false)
    catch _ => return (#[], false)

private def rewriteEvidence (source : String) (ctx : ContextInfo) (tactic : TacticInfo) :
    IO (Array Json × Bool) := do
  let kind := tactic.stx.getKind
  unless kind == ``Parser.Tactic.rwSeq || kind == ``Parser.Tactic.rewriteSeq do
    return (#[], false)
  let rules := tactic.stx[2][1].getArgs.filter (·.isOfKind ``Parser.Tactic.rwRule)
  if rules.isEmpty then
    return (#[], false)
  let some goal := tactic.goalsBefore.head? | return (#[], false)
  let some decl := tactic.mctxBefore.findDecl? goal | return (#[], false)
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? goal | return (#[], false)
  let .targets hypotheses target := Tactic.expandOptLocation tactic.stx[3]
    | return (#[], false)
  if target then
    if let (#[hypothesis], #[rule]) := (hypotheses, rules) then
      return ← mixedRewriteEvidence source ctx tactic decl assignment hypothesis rule
  -- For local rewrites, require a single independently cast hypothesis. Dependent or
  -- multiple local rewrites can alter more of the context than this cast reports.
  let mut location : Option Name := none
  let mut initialProof := assignment
  if !(target && hypotheses.isEmpty) then
    let #[hypothesis] := hypotheses | return (#[], false)
    unless !target && hypothesis.isIdent && rules.size == 1 do return (#[], false)
    let assigned := assignment.consumeMData
    unless assigned.getAppFn.isMVar && assigned.getAppNumArgs == 1 do return (#[], false)
    let cast := assigned.appArg!.consumeMData
    unless cast.isAppOfArity ``Eq.mp 4 do return (#[], false)
    let .fvar oldId := cast.appArg!.consumeMData | return (#[], false)
    let some oldHyp := decl.lctx.find? oldId | return (#[], false)
    unless oldHyp.userName == hypothesis.getId do return (#[], false)
    location := some oldHyp.userName
    initialProof := cast
  let castKind := if target then ``Eq.mpr else ``Eq.mp
  { ctx with mctx := tactic.mctxAfter }.runMetaM decl.lctx <|
    withLCtx decl.lctx decl.localInstances do
      try
        let mut proof := initialProof
        let mut steps := #[]
        for syntaxRule in rules do
          let some span := sourceSpan source syntaxRule | return (#[], false)
          let some (oldGoal, newGoal, oldTerm, newTerm, equality, rest) :=
            rewriteCast? (← instantiateMVars proof) castKind | return (#[], false)
          let backwards := !syntaxRule[0].isNone
          let oriented := equality.consumeMData
          unless !backwards || oriented.isAppOfArity ``Eq.symm 4 do
            return (#[], false)
          let original := (if backwards then oriented.appArg! else oriented).consumeMData
          let ruleProof := if original.isAppOfArity ``propext 3 then original.appArg! else original
          let relation ← instantiateMVars (← inferType ruleProof)
          unless !relation.hasMVar && !ruleProof.hasMVar &&
              (relation.isAppOfArity ``Eq 3 || relation.isAppOfArity ``Iff 2) do
            return (#[], false)
          let some inference := ← proofInference ruleProof relation [] | return (#[], false)
          let ruleName ← match ruleProof.getAppFn.consumeMData with
            | .fvar id => pure (← id.getDecl).userName.toString
            | .const name _ => pure name.toString
            | _ => return (#[], false)
          if let some name := location then
            let some next := tactic.goalsAfter.head? | return (#[], false)
            let some nextDecl := tactic.mctxAfter.findDecl? next | return (#[], false)
            let some newHyp := nextDecl.lctx.findFromUserName? name | return (#[], false)
            unless (← isDefEq decl.type nextDecl.type) && (← isDefEq newHyp.type newGoal) do
              return (#[], false)
          let fields := [
            ("span", spanJson span),
            ("before", toJson (← ppExpr oldTerm).pretty),
            ("after", toJson (← ppExpr newTerm).pretty),
            ("goalBefore", toJson (← ppExpr oldGoal).pretty),
            ("goalAfter", toJson (← ppExpr newGoal).pretty),
            ("relation", toJson (← ppExpr relation).pretty),
            ("direction", toJson (if backwards then "backward" else "forward")),
            ("rule", toJson ruleName),
            ("inference", inference)
          ] ++ (location.map fun name => [("location", toJson (Name.toString name))]).getD []
          steps := steps.push (Json.mkObj fields)
          proof := rest
        let finalProof := (← instantiateMVars proof).consumeMData
        let closed := target && tactic.goalsAfter.isEmpty && finalProof.isAppOfArity ``Eq.refl 2
        return (steps, closed)
      catch _ =>
        return (#[], false)

private def calcProofSpan (source : String) (step : Syntax) : Option Syntax.Range := do
  if step.isOfKind ``calcFirstStep then
    match (⟨step⟩ : TSyntax ``calcFirstStep) with
    | `(calcFirstStep| $_ := $proof) => sourceSpan source proof
    | _ => none
  else
    match (⟨step⟩ : TSyntax ``calcStep) with
    | `(calcStep| $_ := $proof) => sourceSpan source proof
    | _ => none

private partial def calcProofInfo (source : String) (span : Syntax.Range) (tree : InfoTree)
    (ctx? : Option ContextInfo) : Option (ContextInfo × LocalContext × Expr × Option Expr) :=
  match tree with
  | .hole _ => none
  | .context partialCtx tree => calcProofInfo source span tree (partialCtx.mergeIntoOuter? ctx?)
  | .node info children => Id.run do
    if let some ctx := ctx? then
      if sourceSpan source info.stx == some span then
        match info with
        | .ofTacticInfo tactic =>
          if tactic.stx.isOfKind ``Parser.Term.byTactic then
            if let some goal := tactic.goalsBefore.head? then
              if let some decl := tactic.mctxBefore.findDecl? goal then
                return some (ctx, decl.lctx, decl.type, none)
        | .ofTermInfo term =>
          if !term.isBinder then
            if let some expected := term.expectedType? then
              return some (ctx, term.lctx, expected, some term.expr)
        | _ => pure ()
    return children.findSome? (calcProofInfo source span · (info.updateContext? ctx?))

/-- Split calc into the written links, using elaborated proof types to expand each underscore. -/
private def calcLinkNodes (source : String) (ctx : ContextInfo) (tactic : TacticInfo)
    (tree : InfoTree) (children : Array TacticNode) : IO (Option (Array TacticNode)) := do
  unless tactic.stx.isOfKind ``calcTactic do
    return none
  let some steps := tactic.stx.find? (·.isOfKind ``calcSteps) | return none
  let syntaxSteps := #[steps[0]] ++ steps[1].getArgs
  let mut links := #[]
  let mut remaining := children
  for step in syntaxSteps do
    let some span := sourceSpan source step | return none
    let some proofSpan := calcProofSpan source step | return none
    let some (termCtx, locals, type, proof) := calcProofInfo source proofSpan tree (some ctx)
      | return none
    let result ← { termCtx with mctx := tactic.mctxAfter }.runMetaM locals do
      try
        let claim ← instantiateMVars type
        if claim.hasMVar || claim.hasLooseBVars || !(← isProp claim) then return none
        let inference ← match proof with
          | some expr =>
            if (← instantiateMVars expr).hasMVar then pure none
            else proofInference expr claim []
          | none => pure none
        return some ((← ppExpr claim).pretty, inference)
      catch _ => return none
    let some (claim, inference) := result | return none
    let inLink (node : TacticNode) := span.start <= node.span.start && node.span.stop <= span.stop
    let substeps := remaining.filter inLink
    remaining := remaining.filter (!inLink ·)
    let kind := `calcLink
    let fields := nodeFields source kind span #[] #[] substeps ++ [
      ("claim", toJson claim)
    ] ++ (inference.map fun evidence => [("inference", evidence)]).getD []
    links := links.push ⟨kind, span, Json.mkObj fields⟩
  if links.isEmpty || !remaining.isEmpty then return none
  return some links

/-- Lean records sequencing and token scaffolding in addition to executable tactics. -/
private def isScaffolding (stx : Syntax) : Bool :=
  let kind := stx.getKind
  stx.isAtom || stx.isIdent || kind.isAnonymous || kind == nullKind ||
    kind == ``Parser.Term.byTactic || kind == `Lean.cdotTk || kind == ``calcSteps ||
    kind.toString.startsWith "Lean.Parser.Tactic.tacticSeq"

private def canIntroduceFact (kind : Name) : Bool :=
  let parserName := kind.toString
  parserName.startsWith "Lean.Parser.Tactic.tacticHave" ||
    parserName.startsWith "Lean.Parser.Tactic.tacticLet" ||
    kind == `Lean.Parser.Tactic.have

/-- InfoTree retains abandoned alternatives for IDE tooling. Report these tactics as a single step. -/
private def hidesBacktracking (kind : Name) : Bool :=
  let parserName := kind.toString
  kind == `Lean.Parser.Tactic.first || kind == `Lean.Parser.Tactic.anyGoals ||
    kind == `Lean.Parser.Tactic.failIfSuccess || kind == `Lean.Parser.Tactic.repeat' ||
    parserName.startsWith "Lean.Parser.Tactic.tacticTry" ||
    parserName.startsWith "Lean.Parser.Tactic.tacticRepeat" ||
    parserName.startsWith "Lean.Parser.Tactic.simp"

private def stableSimpAncestor : Info → Bool
  | .ofMacroExpansionInfo _ => false
  | .ofTacticInfo tactic =>
    let kind := tactic.stx.getKind
    -- Only known committed sequencing forms may contain a published simplification.
    -- Other wrappers may retry, branch, or deliberately retain abandoned InfoTree nodes.
    kind == ``Parser.Term.byTactic || kind == `by || kind == `Lean.cdot ||
      kind == ``calcTactic || kind == ``calcSteps || kind == nullKind ||
      [`Lean.Parser.Tactic.case, `Lean.Parser.Tactic.case', `Lean.Parser.Tactic.focus,
       `Lean.Parser.Tactic.paren, `Lean.Parser.Tactic.tacticHave__,
       `Lean.Parser.Tactic.withAnnotateState].contains kind ||
      (kind == ``Parser.Tactic.exact && tactic.stx[1].isOfKind ``Parser.Term.byTactic) ||
      kind.toString.startsWith "Lean.Parser.Tactic.tacticSeq"
  | _ => true

private def structuralKind (kind : Name) : Option String :=
  if [`Lean.cdot, ``Parser.Tactic.case, ``Parser.Tactic.case'].contains kind then some "branch"
  else if kind == `Lean.Parser.Tactic.«tactic_<;>_» then some "allSubgoals"
  else if kind == ``Parser.Tactic.exact then some "exactBy"
  else if [``Parser.Tactic.change, ``Parser.Tactic.show].contains kind then some "changeTarget"
  else if kind == ``Parser.Tactic.constructor then some "constructor"
  else if kind == ``Parser.Tactic.refine then some "refine"
  else if kind == `Lean.Parser.Tactic.rintro then some "rintro"
  else if kind == `«tacticBy_cases_:_» then some "byCases"
  else if kind == ``Parser.Tactic.obtain then some "obtain"
  else if kind == `Lean.Elab.Tactic.Ext.ext then some "extensionality"
  else if kind == `Lean.Parser.Tactic.congr then some "congruence"
  else if kind == `Mathlib.Tactic.filterUpwards then some "filterUpwards"
  else if kind.toString.startsWith "Lean.Parser.Tactic.tacticHave" then some "inlineHave"
  else none

private def structuralFormula (claim : Expr) : MetaM Json := do
  let claim ← instantiateMVars claim
  return Json.mkObj <| [("conclusion", toJson (← ppExpr claim).pretty)] ++
    (← conceptField "concept" claim)

private def structuralSubgoal (goal : MVarId) (previous : LocalContext) : MetaM Json := do
  let result ← goal.getDecl
  withLCtx result.lctx result.localInstances do
    let conclusion ← instantiateMVars result.type
    let introduced ← introducedBinderEvidence previous
    let removed ← previous.getFVarIds.filterMapM fun id => do
      let some decl := previous.find? id | return none
      if !visibleBinder decl || (result.lctx.find? id).isSome then return none
      return some decl.userName.toString
    return Json.mkObj <| [
      ("conclusion", toJson (← ppExpr conclusion).pretty),
      ("introducedBinders", toJson introduced), ("removedBinders", toJson removed)
    ] ++ (← conceptField "concept" conclusion)

private def structuralRuleFields (proof : Expr) : MetaM (List (String × Json)) := do
  let some rule := proof.getAppFn.constName? | return []
  let env ← getEnv
  let moduleName := env.getModuleIdxFor? rule >>= (env.header.moduleNames[·.toNat]?)
  return [("rule", toJson rule.toString)] ++
    (moduleName.map fun name => [("ruleModule", toJson name.toString)]).getD []

private def structuralHypotheses (proof : Expr) : MetaM (Array Json) := do
  let referenced := (collectFVars {} proof).fvarSet
  let mut hypotheses := #[]
  for id in (← getLCtx).getFVarIds do
    if referenced.contains id then
      let decl ← id.getDecl
      if visibleBinder decl && (← isProp decl.type) then
        let unfolded ← whnf decl.type
        let unpacked ← if unfolded.isAppOfArity ``Exists 2 then
          pure [("unpacked", ← structuralFormula unfolded)]
        else pure []
        hypotheses := hypotheses.push <| Json.mkObj ([
          ("name", toJson decl.userName.toString), ("claim", ← structuralFormula decl.type)
        ] ++ unpacked)
  return hypotheses

private def parameterizedHaveInference (proof claim : Expr) (binders : Array Json) :
    Nat → MetaM (Option (Array Json × Json))
  | 0 => pure none
  | fuel + 1 => do
    let proof := proof.consumeMData
    match proof, claim.consumeMData with
    | .lam name type body info, .forallE _ domain target _ =>
      unless ← isDefEq type domain do return none
      let displayName := (← getLCtx).getUnusedName (if name.isAnonymous then `x else name)
      withLocalDecl displayName info type fun parameter => do
        let binder ← binderEvidence (← parameter.fvarId!.getDecl)
        parameterizedHaveInference (body.instantiate1 parameter) (target.instantiate1 parameter)
          (binders.push binder) fuel
    | _, _ =>
      if binders.isEmpty then return none
      let some inference ← proofInference proof claim [] | return none
      return some (binders, inference)

private def checkedRefine : Nat → Expr → Expr → MetaM (Option (Array MVarId × Array Json))
  | 0, _, _ => pure none
  | fuel + 1, proof, goal => do
    let proof := proof.consumeMData
    if let .mvar id := proof then
      return some (#[id], #[])
    match proof.getAppFn.constName?, proof.getAppArgs with
    | some ``Exists.intro, #[_, predicate, witness, evidence] =>
      if witness.hasMVar then return none
      checkedRefine fuel evidence (mkApp predicate witness).headBeta
    | some ``And.intro, #[leftType, rightType, left, right] =>
      let some (leftGoals, leftFacts) ← checkedRefine fuel left leftType | return none
      let some (rightGoals, rightFacts) ← checkedRefine fuel right rightType | return none
      return some (leftGoals ++ rightGoals, leftFacts ++ rightFacts)
    | _, _ =>
      if proof.hasMVar || goal.hasMVar then return none
      let some inference ← proofInference proof goal [] | return none
      return some (#[], #[inference])

private def structuralProofEvidence (ctx : ContextInfo) (tactic : TacticInfo) :
    IO (Option Json) := do
  let some mode := structuralKind tactic.stx.getKind | return none
  let some before := tactic.goalsBefore.head? | return none
  if (tactic.mctxBefore.getExprAssignmentCore? before).isSome then return none
  let some initial := tactic.mctxBefore.findDecl? before | return none
  let some assigned := tactic.mctxAfter.getExprAssignmentCore? before | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM initial.lctx <|
    withLCtx initial.lctx initial.localInstances do
      try
        let proof := (← instantiateMVars assigned).consumeMData
        let target ← instantiateMVars initial.type
        if mode == "inlineHave" then
          let .letE name claim value _ true := proof | return none
          let some next := tactic.goalsAfter.head? | return none
          let nextDecl ← next.getDecl
          let some fact := nextDecl.lctx.findFromUserName? name | return none
          unless (initial.lctx.find? fact.fvarId).isNone && (← isDefEq claim fact.type) do
            return none
          let some (binders, inference) ← parameterizedHaveInference value claim #[] 8 | return none
          return some <| Json.mkObj [
            ("kind", toJson mode), ("initial", ← structuralFormula target),
            ("claim", ← structuralFormula claim), ("quantifiedBinders", toJson binders),
            ("inference", inference), ("goals", toJson (#[] : Array Json))
          ]
        let related ← getMVarsNoDelayed proof
        let fresh := tactic.goalsAfter.filter fun goal =>
          related.contains goal && !tactic.goalsBefore.contains goal
        let closed := related.isEmpty && !proof.hasSorry
        let mut extras := []
        if ["branch", "allSubgoals", "exactBy"].contains mode then
          unless closed do return none
          if mode == "exactBy" && (tactic.stx.find? (·.isOfKind ``Parser.Term.byTactic)).isNone then
            return none
        else
          if fresh.isEmpty || fresh.length != related.size then return none
          if mode == "changeTarget" then
            let [after] := fresh | return none
            let remaining ← after.getDecl
            unless remaining.lctx.getFVarIds == initial.lctx.getFVarIds &&
                (← isDefEq remaining.type target) do return none
          else if mode == "constructor" then
            let some rule := proof.getAppFn.constName? | return none
            let some (.ctorInfo _) := (← getEnv).find? rule | return none
          else if mode == "refine" then
            unless proof.isAppOfArity ``And.intro 4 || proof.isAppOfArity ``Exists.intro 4 do
              return none
            let some (covered, discharges) ← checkedRefine 16 proof target | return none
            unless covered.size == fresh.length && fresh.all covered.contains do return none
            extras := [("inferences", toJson discharges)]
          else if mode == "rintro" then
            if let .forallE _ assumption _ _ := target.consumeMData then
              if ← isProp assumption then
                extras := [("assumption", ← structuralFormula assumption)]
            else if target.isAppOfArity ``Not 1 then
              extras := [("assumption", ← structuralFormula target.appArg!)]
          else if mode == "byCases" then
            unless fresh.length == 2 do return none
          else if mode == "obtain" then
            let hypotheses ← structuralHypotheses proof
            unless !hypotheses.isEmpty do return none
            extras := [("hypotheses", toJson hypotheses)]
          else if mode == "congruence" then
            let [after] := fresh | return none
            let remaining ← after.getDecl
            let_expr Eq _ left right := target | return none
            let .app fn lhs := left | return none
            let .app fn' rhs := right | return none
            let_expr Eq _ subLhs subRhs := remaining.type | return none
            unless (← isDefEq fn fn') && (← isDefEq lhs subLhs) && (← isDefEq rhs subRhs) do
              return none
            extras := [("function", toJson (← ppExpr fn).pretty)]
          else if mode == "filterUpwards" then
            let some rule := proof.getAppFn.constName? | return none
            unless rule == `Filter.mp_mem do return none
            let premises ← proof.getAppArgs.filterMapM fun (arg : Expr) => do
              if arg.hasMVar then return none
              let claim ← inferType arg
              if ← isProp claim then return some (← structuralFormula claim)
              return none
            unless !premises.isEmpty do return none
            let inferences ← proof.getAppArgs.filterMapM fun (arg : Expr) => do
              if arg.hasMVar then return none
              let claim ← inferType arg
              if ← isProp claim then proofInference arg claim [] else pure none
            extras := [("premises", toJson premises), ("inferences", toJson inferences)]
          else
            if (proof.getAppFn.constName?).isNone then return none
          if ["obtain", "rintro"].contains mode &&
              (tactic.stx.find? fun token =>
                (token.isIdent && token.getId.eraseMacroScopes == `rfl) ||
                  (token.isAtom && token.getAtomVal == "rfl")).isSome then
            let changed ← fresh.anyM fun (pending : MVarId) => do
              let after ← pending.getDecl
              return initial.lctx.getFVarIds.any fun id => (after.lctx.find? id).isNone
            if changed then extras := extras ++ [("substitutesEqualities", toJson true)]
          extras := extras ++ (← structuralRuleFields proof)
        let goals ← fresh.toArray.mapM (structuralSubgoal · initial.lctx)
        return some <| Json.mkObj <| [
          ("kind", toJson mode), ("initial", ← structuralFormula target),
          ("closed", toJson closed), ("goals", toJson goals)
        ] ++ extras
      catch _ =>
        return none

/-- Elaboration records a tree, including nested `by` blocks and branches of structured tactics. -/
private partial def extractNodes (source : String) (proofSpan : Syntax.Range)
    (theoremName : Name) (traceMessages : SimpTraceMessages) (stableSimp : Bool)
    (tree : InfoTree) (ctx? : Option ContextInfo) : IO (Array TacticNode) := do
  match tree with
  | .hole _ => return #[]
  | .context partialCtx inner =>
    extractNodes source proofSpan theoremName traceMessages stableSimp inner (partialCtx.mergeIntoOuter? ctx?)
  | .node info inner =>
    let innerCtx? := info.updateContext? ctx?
    let mut children := #[]
    let hidesChildren : Bool := match info with
      | .ofTacticInfo tactic => hidesBacktracking tactic.stx.getKind &&
          (sourceSpan source tactic.stx).any fun span =>
            proofSpan.start <= span.start && span.stop <= proofSpan.stop
      | _ => false
    unless hidesChildren do
      for child in inner do
        children := children ++ (← extractNodes source proofSpan theoremName traceMessages
          (stableSimp && stableSimpAncestor info) child innerCtx?)
    let (some ctx, .ofTacticInfo tactic) := (ctx?, info) | return children
    if ctx.parentDecl?.isSome && ctx.parentDecl? != some theoremName then
      return children
    let some span := sourceSpan source tactic.stx | return children
    if span.start < proofSpan.start || proofSpan.stop < span.stop || isScaffolding tactic.stx then
      return children
    let kind := tactic.stx.getKind
    if let some child := children[0]? then
      if children.size == 1 && child.span == span && child.kind == kind then
        return children
    let goalsBefore ← renderGoals ctx tactic.mctxBefore tactic.goalsBefore
    let goalsAfter ← renderGoals ctx tactic.mctxAfter tactic.goalsAfter
    let visible ← localFacts ctx tactic.mctxBefore tactic.goalsBefore
    let introduced ← if canIntroduceFact kind then do
      let after ← localFacts ctx tactic.mctxAfter tactic.goalsAfter
      pure <| after.filter fun id => !visible.contains id
    else pure #[]
    let claims ← introduced.mapM (factClaim ctx tactic.mctxAfter tactic.goalsAfter)
    let inlineFact := if children.isEmpty && introduced.size == 1 then introduced[0]? else none
    let inference ← inferenceEvidence ctx tactic inlineFact
    let witnessFields ← existentialWitnessEvidence ctx tactic
    let structural ← structuralProofEvidence ctx tactic
    let binders ← introEvidence ctx tactic
    let transitions ← goalTransitionEvidence ctx tactic
    let simpCertificate ← certifiedSimpEvidence ctx tactic
    let simpaCertificate ← certifiedSimpaEvidence source ctx tactic tree
    let simpTrace ← if stableSimp then observedSimpRewrites source traceMessages tactic tree span
      else pure none
    let positivity ← positivityEvidence ctx tactic
    let arithmetic ← linarithEvidence ctx tactic
    let ringCertificate ← certifiedRingEvidence ctx tactic
    let abelCertificate ← certifiedAbelEvidence ctx tactic
    let numericCertificate ← certifiedNumericEvidence ctx tactic
    let (rewrites, rewriteClosed) ← rewriteEvidence source ctx tactic
    let links? ← calcLinkNodes source ctx tactic tree children
    let renderedChildren := links?.getD children
    let factsJson (facts : Array FVarId) : Json := toJson (facts.map (·.name.toString))
    let fields := nodeFields source kind span goalsBefore goalsAfter renderedChildren ++
      (inference.map fun evidence => [("inference", evidence)]).getD [] ++ witnessFields ++
      (if binders.isEmpty then [] else [("introducedBinders", toJson binders)]) ++
      (structural.map fun evidence => [("structuralEvidence", evidence)]).getD [] ++
      (if transitions.isEmpty then [] else [("goalTransitions", toJson transitions)]) ++
      (simpCertificate.map fun evidence => [("certifiedSimplification", evidence)]).getD [] ++
      (simpaCertificate.map fun evidence => [("certifiedSimpa", evidence)]).getD [] ++
      (simpTrace.map fun evidence => [("simpRewriteTrace", evidence)]).getD [] ++
      (ringCertificate.map fun evidence => [("certifiedRingNormalization", evidence)]).getD [] ++
      (abelCertificate.map fun evidence => [("certifiedAbelNormalization", evidence)]).getD [] ++
      (numericCertificate.map fun evidence => [("certifiedNumericCalculation", evidence)]).getD [] ++
      (positivity.map fun evidence => [("positivityProof", evidence)]).getD [] ++
      (arithmetic.map fun evidence => [("linarithCertificate", evidence)]).getD [] ++
      (if rewrites.isEmpty then [] else [("rewriteSteps", toJson rewrites),
        ("rewriteClosesByReflexivity", toJson rewriteClosed)]) ++
      (if links?.isSome then [("calcLinksKnown", toJson true)] else [])
    return #[⟨kind, span, Json.mkObj <| fields ++ [
      ("introducedFacts", factsJson introduced),
      ("introducedClaims", toJson claims),
      ("usedFacts", factsJson (usedFacts tactic visible))
    ]⟩]

private def error (message : String) : IO α := throw (IO.userError message)

private def rejectErrors (messages : MessageLog) : IO Unit := do
  if messages.hasErrors then
    let errors ← (messages.toList.filter (·.severity == .error)).mapM (·.toString)
    error (String.intercalate "\n" errors)

private def findProofSpan (source : String) (input : Parser.InputContext) (commands : Array Syntax)
    (ranges : DeclarationRanges) : Option Syntax.Range :=
  let declarationNamePos := input.fileMap.ofPosition ranges.selectionRange.pos
  commands.findSome? fun cmd => do
    let decl ← cmd.find? fun stx =>
      stx.isOfKind ``Parser.Command.theorem &&
        stx[1].getPos? == some declarationNamePos
    let val := decl[3]
    let body := if val.isOfKind ``Parser.Command.declValSimple then val[1] else val
    sourceSpan source body

private structure ProofScope where
  locals : LocalContext
  mctx : MetavarContext
  conclusion : Expr

/-- Find the input scope of the proof, before a tactic moves a target binder into scope. -/
private partial def initialProofScope (source : String) (span : Syntax.Range)
    (tree : InfoTree) (ctx? : Option ContextInfo := none) : Option ProofScope :=
  match tree with
  | .hole _ => none
  | .context partialCtx inner =>
    initialProofScope source span inner (partialCtx.mergeIntoOuter? ctx?)
  | .node info inner => Id.run do
    if let .ofTacticInfo t := info then
      if t.stx.isOfKind ``Parser.Term.byTactic && sourceSpan source t.stx == some span then
        if let some goal := t.goalsBefore.head? then
          if let some decl := t.mctxBefore.findDecl? goal then
            return some ⟨decl.lctx, t.mctxBefore, decl.type⟩
    if let (.ofTermInfo term, some ctx) := (info, ctx?) then
      if !term.isBinder && !term.stx.isOfKind ``Parser.Term.byTactic &&
          sourceSpan source term.stx == some span then
        if let some conclusion := term.expectedType? then
          return some ⟨term.lctx, ctx.mctx, conclusion⟩
    return inner.findSome? (initialProofScope source span · (info.updateContext? ctx?))

private partial def renderStatement (type : Expr) (binderCount : Nat)
    (binders : Array Json := #[]) : MetaM (Array Json × String × Option Json) := do
  if binderCount == 0 then
    return (binders, (← ppExpr type).pretty, ← conceptEvidence type)
  if let .forallE name domain body info := type.consumeMData then
    withLocalDecl name info domain fun localVar => do
      let binder ← binderEvidence (← localVar.fvarId!.getDecl)
      renderStatement (body.instantiate1 localVar) (binderCount - 1) (binders.push binder)
  else
    return (binders, (← ppExpr type).pretty, ← conceptEvidence type)

/-- Match theorem parameters to the initial local declarations and stop at the original target. -/
private partial def statementBinderCount (type conclusion : Expr)
    (locals : Array LocalDecl) (count : Nat := 0) : MetaM (Option Nat) := do
  if ← isDefEq type conclusion then
    return some count
  let .forallE name domain body _ := type.consumeMData | return none
  let some decl := locals.find? (·.userName.eraseMacroScopes == name.eraseMacroScopes)
    | return none
  unless ← isDefEq domain decl.type do
    return none
  statementBinderCount (body.instantiate1 decl.toExpr) conclusion
    (locals.filter (·.fvarId != decl.fvarId)) (count + 1)

private def statementEvidence (env : Environment) (type : Expr)
    (scope? : Option ProofScope) : IO (Array Json × String × Bool × Option Json) := do
  let action : MetaM (Array Json × String × Bool × Option Json) := do
    let binderCount? ← match scope? with
    | none => pure none
    | some scope => withLCtx scope.locals {} do
      let conclusion ← instantiateMVars scope.conclusion
      if conclusion.hasMVar then pure none
      else
        -- Ambient section variables and elaborator-only locals need not be theorem parameters.
        let locals := scope.locals.getFVarIds.filterMap scope.locals.find?
        try statementBinderCount type conclusion locals catch _ => pure none
    let (binders, conclusion, concept?) ← renderStatement type (binderCount?.getD 0)
    return (binders, conclusion, binderCount?.isSome, concept?)
  -- This action reads elaboration-time locals and metavariables. Fresh IDs must not collide
  -- with the IDs allocated by the frontend's default name generator.
  return (← (action.run' {} { mctx := (scope?.map (·.mctx)).getD {} }).toIO
    { fileName := "<proof-trace>", fileMap := default }
    { env, ngen := { namePrefix := `palsProofTraceStatement } }).1

private def declarationEvidence (env : Environment) (theoremName : Name)
    (type : Expr) : IO (Option DeclarationRanges × String × Array Name) := do
  let action : CoreM _ := do
    let ranges ← findDeclarationRangesCore? theoremName
    let statement ← (return (← ppExpr type).pretty : MetaM String).run'
    let axioms ← collectAxioms theoremName
    return (ranges, statement, axioms)
  return (← action.toIO { fileName := "<proof-trace>", fileMap := default } { env }).1

unsafe def run (sourcePath theoremText : String) : IO Unit := do
  initSearchPath (← getBuildDir)
  enableInitializersExecution
  let source ← IO.FS.readFile sourcePath
  let input := Parser.mkInputContext source sourcePath
  let theoremName := theoremText.toName
  let (header, parserState, headerMessages) ← Parser.parseHeader input
  rejectErrors headerMessages
  let opts := (Elab.async.set {} false).setBool `trace.Meta.Tactic.simp.rewrite true
    |>.setBool `trace.Meta.Tactic.simp.discharge true
    |>.setBool `tactic.simp.trace true
  let (env, messages) ← Elab.processHeader header opts headerMessages input (mainModule := `PalsTraceInput)
  rejectErrors messages
  let frontend ← IO.processCommands input parserState (Command.mkState env messages opts)
  let state := frontend.commandState
  rejectErrors state.messages
  let env := state.env.setExporting false
  let some (.thmInfo theoremInfo) := env.find? theoremName
    | error s!"theorem not found: {theoremText}"
  if (env.getModuleIdxFor? theoremName).isSome then
    error s!"theorem is imported instead of declared in the input source: {theoremText}"
  let (ranges, statement, axioms) ← declarationEvidence env theoremName theoremInfo.type
  if theoremInfo.value.hasSorry || axioms.contains `sorryAx then
    error s!"theorem depends on sorryAx: {theoremText}"
  let some proofSpan := ranges.bind (findProofSpan source input frontend.commands)
    | error s!"could not locate the proof source for {theoremText}"
  let (statementBinders, statementConclusion, statementScopeKnown, statementConcept?) ←
    statementEvidence env theoremInfo.type
      (state.infoState.trees.findSome? (initialProofScope source proofSpan ·))
  let traceMessages := simpTraceMessages state.messages input proofSpan
  let mut nodes := #[]
  for tree in state.infoState.trees do
    nodes := nodes ++ (← extractNodes source proofSpan theoremName traceMessages true tree none)
  let term :=
    if nodes.isEmpty then
      Json.mkObj (nodeFields source `term proofSpan #[] #[] #[])
    else Json.null
  let result := Json.mkObj <| [
    ("theorem", toJson theoremName.toString),
    ("statement", toJson statement),
    ("statementBinders", toJson statementBinders),
    ("statementConclusion", toJson statementConclusion),
    ("statementScopeKnown", toJson statementScopeKnown),
    ("leanVersion", toJson Lean.versionString),
    ("axioms", toJson (axioms.map (·.toString))),
    ("sourceText", toJson source),
    ("term", term),
    ("nodes", toJson (nodes.map (·.json)))
  ] ++ (statementConcept?.map fun concept => [("statementConclusionConcept", concept)]).getD []
  IO.println result.compress

end PalsProofTrace

unsafe def main : List String → IO UInt32
  | [source, theoremName] => do
    try
      PalsProofTrace.run source theoremName
      return 0
    catch e =>
      IO.eprintln e.toString
      return 1
  | _ => do
    IO.eprintln "usage: lean --run ProofTrace.lean SOURCE_FILE THEOREM"
    return 2
