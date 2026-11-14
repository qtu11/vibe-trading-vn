import { render, screen } from "@testing-library/react";
import { ExecutionPanel } from "../ExecutionPanel";
import { classifyToolPhase, groupStepsIntoPhases } from "../executionPhases";
import type { ToolCallEntry } from "@/types/agent";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock("../ToolProgressIndicator", () => ({ ToolProgressIndicator: () => null }));

function step(tool: string, status: ToolCallEntry["status"]): ToolCallEntry {
  return { id: tool, tool, status, arguments: {}, timestamp: 0 };
}

it("counts failed calls across phases consistently with each phase's error count", () => {
  render(<ExecutionPanel toolCalls={[step("read_url", "error"), step("get_market_data", "error"), step("vietnam_comparables", "error")]} />);
  expect(screen.getByText("3 execution.failedPhases")).toBeInTheDocument();
});

it("keeps a phase running while another call has failed and groups scrapes with collection", () => {
  expect(classifyToolPhase("concurrent_scraper")).toBe("collection");
  const [group] = groupStepsIntoPhases([step("read_url", "error"), step("concurrent_scraper", "running")]);
  expect(group).toMatchObject({ id: "collection", errors: 1, status: "running" });
});

it("marks a stage done once it recovers, and keeps the failure count", () => {
  // The report stage failed four exports and then produced the file. The
  // panel used to stay red for the whole run because of the earlier failures.
  const [group] = groupStepsIntoPhases([
    step("export_research_report", "error"),
    step("export_research_report", "error"),
    step("export_research_report", "ok"),
  ]);
  expect(group).toMatchObject({ id: "reporting", errors: 2, status: "done" });
});

it("marks a stage failed when its last call failed", () => {
  const [group] = groupStepsIntoPhases([
    step("export_research_report", "ok"),
    step("export_research_report", "error"),
  ]);
  expect(group).toMatchObject({ id: "reporting", errors: 1, status: "error" });
});

it("files the report export under reporting, not under data collection", () => {
  // "export_research_report" contains "search" inside "research", so the
  // pattern rules filed the finished document as part of the gathering stage.
  expect(classifyToolPhase("export_research_report")).toBe("reporting");
  expect(classifyToolPhase("render_shadow_report")).toBe("reporting");
  expect(classifyToolPhase("get_research_reports")).toBe("collection");
  expect(classifyToolPhase("web_search")).toBe("collection");
  expect(classifyToolPhase("read_url")).toBe("collection");
  expect(classifyToolPhase("run_swarm")).toBe("research");
});
