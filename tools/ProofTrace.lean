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

/-- Report the applied rule and its proof-valued arguments from Lean's goal assignment. -/
private def inferenceEvidence (ctx : ContextInfo) (tactic : TacticInfo) : IO (Option Json) := do
  let kind := tactic.stx.getKind
  unless kind == ``Parser.Tactic.apply || kind == ``Parser.Tactic.exact do
    return none
  let some goal := tactic.goalsBefore.head? | return none
  if (tactic.mctxBefore.getExprAssignmentCore? goal).isSome then
    return none
  let some target := tactic.mctxBefore.findDecl? goal | return none
  let some assignment := tactic.mctxAfter.getExprAssignmentCore? goal | return none
  { ctx with mctx := tactic.mctxAfter }.runMetaM target.lctx <|
    withLCtx target.lctx target.localInstances do
      try
        let proof := (← instantiateMVars assignment).consumeMData
        let args := proof.getAppArgs
        let unresolved ← getMVars proof
        let (rule, ruleKind, assumption, injectiveFunction?, ruleDoc?) ←
          match proof.getAppFn.consumeMData with
          | .fvar id => do
            let localDecl ← id.getDecl
            let ruleType := (← instantiateMVars localDecl.type).consumeMData
            let assumption := args.isEmpty && (← isProp ruleType)
            let injectiveFunction? :=
              if !args.isEmpty && ruleType.isAppOfArity ``Function.Injective 3 then
                some ruleType.appArg!
              else none
            pure (localDecl.userName.toString, "local", assumption, injectiveFunction?, none)
          | .const name _ => do
            let ruleDoc? ← findDocString? (← getEnv) name
            pure (name.toString, "declaration", false, none, ruleDoc?)
          | _ => return none
        let mut premises := #[]
        let mut premiseGoals := #[]
        let mut closedPremiseTypes := true
        for arg in args do
          let type ← instantiateMVars (← inferType arg)
          if ← isProp type then
            premises := premises.push (← ppExpr type).pretty
            closedPremiseTypes := closedPremiseTypes && !type.hasMVar
            if let .mvar premiseGoal := arg.consumeMData then
              if !type.hasMVar && tactic.goalsAfter.contains premiseGoal &&
                  !(← premiseGoal.isDelayedAssigned) then
                let premiseDecl ← premiseGoal.getDecl
                if premiseDecl.lctx.getFVarIds == target.lctx.getFVarIds then
                  premiseGoals := premiseGoals.push premiseGoal
        let conclusionType ← instantiateMVars target.type
        let conclusion ← ppExpr conclusionType
        let complete := closedPremiseTypes && !proof.hasMVar && !conclusionType.hasMVar
        -- A hidden witness, metavariable under a proof argument, or universe constraint can
        -- invalidate a conditional reading of the displayed propositions alone.
        let premisesSuffice := closedPremiseTypes && !proof.hasLevelMVar &&
          !conclusionType.hasMVar &&
          unresolved.all premiseGoals.contains
        let fields := [
          ("rule", toJson rule), ("conclusion", toJson conclusion.pretty),
          ("ruleKind", toJson ruleKind), ("premises", toJson premises),
          ("assumption", toJson assumption), ("complete", toJson complete),
          ("premisesSuffice", toJson premisesSuffice)
        ] ++ (ruleDoc?.map fun doc => [("ruleDoc", toJson doc)]).getD []
        let fields ← match injectiveFunction? with
          | some fn => pure <| fields ++ [("injectiveFunction", toJson (← ppExpr fn).pretty)]
          | none => pure fields
        return some (Json.mkObj fields)
      catch _ =>
        -- Contexts containing unresolved or unavailable elaborator details can still show the goals.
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
  stx.isAtom || kind.isAnonymous || kind == nullKind ||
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
    let inference ← inferenceEvidence ctx tactic
    let factsJson (facts : Array FVarId) : Json := toJson (facts.map (·.name.toString))
    let fields := nodeFields source kind span goalsBefore goalsAfter children ++
      (inference.map fun evidence => [("inference", evidence)]).getD []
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
  let mut nodes := #[]
  for tree in state.infoState.trees do
    nodes := nodes ++ (← extractNodes source proofSpan theoremName tree none)
  let term :=
    if nodes.isEmpty then
      Json.mkObj (nodeFields source `term proofSpan #[] #[] #[])
    else Json.null
  let result := Json.mkObj [
    ("theorem", toJson theoremName.toString),
    ("statement", toJson statement),
    ("leanVersion", toJson Lean.versionString),
    ("axioms", toJson (axioms.map (·.toString))),
    ("sourceText", toJson source),
    ("term", term),
    ("nodes", toJson (nodes.map (·.json)))
  ]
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
