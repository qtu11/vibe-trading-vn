import type { ToolCallEntry } from "@/types/agent";

/**
 * The execution model behind the AI Execution Intelligence Panel.
 *
 * A run is not a flat list of tool calls: it is a sequence of research
 * phases. Flattening them into one wall of rows is what made the old log
 * unreadable, so the panel groups calls into the phases below and shows
 * progress at the phase level first.
 *
 * The classifier is intentionally conservative: a call whose tool matches no
 * rule lands in "analysis", which is the phase the user is already reading.
 */
export type ExecutionPhaseId =
  | "planning"
  | "research"
  | "collection"
  | "modeling"
  | "verification"
  | "reporting";

export interface ExecutionPhaseDefinition {
  id: ExecutionPhaseId;
  labelKey: string;
  /** Lucide icon name is resolved by the caller to keep this module data-only. */
  descriptionKey: string;
}

export const EXECUTION_PHASES: ExecutionPhaseDefinition[] = [
  { id: "planning", labelKey: "execution.phases.planning", descriptionKey: "execution.phases.planningHint" },
  { id: "research", labelKey: "execution.phases.research", descriptionKey: "execution.phases.researchHint" },
  { id: "collection", labelKey: "execution.phases.collection", descriptionKey: "execution.phases.collectionHint" },
  { id: "modeling", labelKey: "execution.phases.modeling", descriptionKey: "execution.phases.modelingHint" },
  { id: "verification", labelKey: "execution.phases.verification", descriptionKey: "execution.phases.verificationHint" },
  { id: "reporting", labelKey: "execution.phases.reporting", descriptionKey: "execution.phases.reportingHint" },
];

/**
 * Tools whose phase is decided by their exact name.
 *
 * The word "research" appears inside "export_research_report", and "search"
 * appears inside "research", so the pattern rules filed the report export
 * under data collection: the panel showed the finished document as part of
 * the gathering stage and the reporting stage stayed empty.
 */
const EXACT_PHASES: Record<string, ExecutionPhaseId> = {
  export_research_report: "reporting",
  render_shadow_report: "reporting",
  report_audit: "verification",
  get_research_reports: "collection",
  research_papers: "collection",
  vietnam_research: "collection",
  search_broker_reports: "collection",
  run_research_autopilot: "research",
  run_research_council: "research",
  scheduled_research: "research",
  read_run_artifact: "reporting",
};

const PHASE_RULES: Array<{ id: ExecutionPhaseId; pattern: RegExp }> = [
  {
    // The deep-research review team is one long blocking call. Filing it
    // under "planning" made a 30-minute review read as a planning step, so
    // it now has its own phase.
    id: "research",
    pattern: /(run_swarm|swarm_)/,
  },
  {
    id: "planning",
    pattern: /(load_skill|spawn_subagent|create_task|update_task|compact|memory|\bplan\b)/,
  },
  {
    // Checked before collection: "financial_rigor" is a verification tool,
    // but the collection rule used to match it on the word "financial" and
    // filed it as data gathering.
    id: "verification",
    pattern: /(validate|validation|rigor|monte_carlo|bootstrap|walk_forward|stress_test|sanity_check|verify|cross_check|audit)/,
  },
  {
    id: "collection",
    // "search" is spelled out tool by tool: as a bare word it matched the
    // "search" inside "research" and filed the report export here.
    pattern: /(market_data|read_url|read_document|read_file|web_search|search_symbol|parallel_web_search|parallel_search|session_search|concurrent_scraper|screen_market|ticker|quote|candle|orderbook|funding|open_interest|filing|news|profile|screener|fred|iwencai|fund_flow|dragon|northbound|margin|block_trade|shareholder|lockup|sector|options_chain|financial_statement|fundamentals|trading_|get_forex|vietnam_research|fetch|search_|bash)/,
  },
  {
    id: "modeling",
    pattern: /(write_file|edit_file|patch|backtest|strategy|signal|scaffold|generate|code|simulate|optimi[sz]e|factor|options_payoff|portfolio)/,
  },
  {
    id: "reporting",
    pattern: /(render_shadow_report|report|artifact|document|export|summary|write_report)/,
  },
];

export function classifyToolPhase(tool: string): ExecutionPhaseId {
  const normalized = (tool || "").toLowerCase();
  const exact = EXACT_PHASES[normalized];
  if (exact) return exact;
  for (const rule of PHASE_RULES) {
    if (rule.pattern.test(normalized)) return rule.id;
  }
  return "modeling";
}

export type PhaseStatus = "pending" | "running" | "done" | "error";

export interface ExecutionPhaseGroup {
  id: ExecutionPhaseId;
  /** Tool calls belonging to this phase, in chronological order. */
  steps: ToolCallEntry[];
  status: PhaseStatus;
  /** Wall-clock milliseconds spent in this phase. */
  elapsedMs: number;
  /** Number of failed calls in this phase. */
  errors: number;
}

/**
 * Merge a phase's calls into a single status.
 *
 * The phase's outcome is its last call. A stage that failed a few times and
 * then succeeded is done - the failures it recovered from stay visible as the
 * error count next to the phase. Marking it "error" because of an earlier
 * failure made a finished stage look broken: on a live run the report stage
 * failed four exports and then produced the file, and the panel stayed red.
 */
function phaseStatus(steps: ToolCallEntry[]): PhaseStatus {
  if (steps.length === 0) return "pending";
  if (steps.some((step) => step.status === "running")) return "running";
  const last = steps[steps.length - 1];
  return last?.status === "error" ? "error" : "done";
}

function stepElapsedMs(step: ToolCallEntry): number {
  if (typeof step.elapsed_ms === "number") return step.elapsed_ms;
  if (typeof step.elapsed_s === "number") return step.elapsed_s * 1000;
  return 0;
}

/**
 * Group tool calls into execution phases.
 *
 * Phases are returned in the canonical research order rather than the order
 * they first appeared, so the panel always reads top-to-bottom as a plan.
 * A phase with no calls is omitted entirely.
 */
export function groupStepsIntoPhases(steps: ToolCallEntry[]): ExecutionPhaseGroup[] {
  const buckets = new Map<ExecutionPhaseId, ToolCallEntry[]>();
  for (const step of steps) {
    const phase = classifyToolPhase(step.tool);
    const bucket = buckets.get(phase);
    if (bucket) bucket.push(step);
    else buckets.set(phase, [step]);
  }

  const groups: ExecutionPhaseGroup[] = [];
  for (const phase of EXECUTION_PHASES) {
    const phaseSteps = buckets.get(phase.id);
    if (!phaseSteps || phaseSteps.length === 0) continue;
    groups.push({
      id: phase.id,
      steps: phaseSteps,
      status: phaseStatus(phaseSteps),
      elapsedMs: phaseSteps.reduce((sum, step) => sum + stepElapsedMs(step), 0),
      errors: phaseSteps.filter((step) => step.status === "error").length,
    });
  }
  return groups;
}

/** The phase that is currently making progress, if any. */
export function activePhaseId(groups: ExecutionPhaseGroup[]): ExecutionPhaseId | null {
  const running = groups.find((group) => group.status === "running");
  return running ? running.id : null;
}
