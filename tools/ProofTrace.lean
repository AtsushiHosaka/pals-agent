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
    `Function.LeftInverse, `Function.RightInverse, `Nontrivial, `IsClosedMap].contains name

private def canonicalSetRelation (name : Name) (args : Array Expr) : Bool :=
  if name == `HasSubset.Subset then
    (args[1]?.bind (·.getAppFn.constName?)) == some `Set.instHasSubset
  else if name == `Membership.mem then
    (args[2]?.bind (·.getAppFn.constName?)) == some `Set.instMembership
  else
    true

/-- Keep notation as data only where the head and its imported meaning were both observed. -/
private def conceptEvidence (expr : Expr) : MetaM (Option Json) := do
  try
    let expr := (← instantiateMVars expr).consumeMData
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
    (goalsAfter : List MVarId) : MetaM (Option Json) := do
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
    if ← isProp type then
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

/-- Lean records sequencing and token scaffolding in addition to executable tactics. -/
private def isScaffolding (stx : Syntax) : Bool :=
  let kind := stx.getKind
  stx.isAtom || stx.isIdent || kind.isAnonymous || kind == nullKind ||
    kind == ``Parser.Term.byTactic || kind == `Lean.cdotTk ||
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

/-- Elaboration records a tree, including nested `by` blocks and branches of structured tactics. -/
private partial def extractNodes (source : String) (proofSpan : Syntax.Range)
    (theoremName : Name) (tree : InfoTree) (ctx? : Option ContextInfo) :
    IO (Array TacticNode) := do
  match tree with
  | .hole _ => return #[]
  | .context partialCtx inner =>
    extractNodes source proofSpan theoremName inner (partialCtx.mergeIntoOuter? ctx?)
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
        children := children ++ (← extractNodes source proofSpan theoremName child innerCtx?)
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
    let binders ← introEvidence ctx tactic
    let transitions ← goalTransitionEvidence ctx tactic
    let factsJson (facts : Array FVarId) : Json := toJson (facts.map (·.name.toString))
    let fields := nodeFields source kind span goalsBefore goalsAfter children ++
      (inference.map fun evidence => [("inference", evidence)]).getD [] ++
      (if binders.isEmpty then [] else [("introducedBinders", toJson binders)]) ++
      (if transitions.isEmpty then [] else [("goalTransitions", toJson transitions)])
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
  let opts := Elab.async.set {} false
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
  let mut nodes := #[]
  for tree in state.infoState.trees do
    nodes := nodes ++ (← extractNodes source proofSpan theoremName tree none)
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
