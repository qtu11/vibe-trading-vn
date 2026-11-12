import { render, screen } from "@testing-library/react";
import { ModelRuntimeBar } from "../ModelRuntimeBar";
import type { LLMSettings } from "@/lib/api";

const settings: LLMSettings = {
  provider: "deepseek",
  model_name: "deepseek-v4-flash",
  base_url: "https://api.deepseek.com",
  api_key_configured: true,
  api_key_required: true,
  temperature: 0,
  timeout_seconds: 120,
  max_retries: 2,
  reasoning_effort: "high",
  sse_timeout_seconds: 90,
  env_path: "agent/.env",
  providers: [{
    name: "deepseek",
    label: "DeepSeek",
    base_url_env: "LANGCHAIN_BASE_URL",
    default_model: "deepseek-chat",
    default_base_url: "https://api.deepseek.com",
    api_key_required: true,
  }],
};

describe("ModelRuntimeBar", () => {
  it("shows provider, provider-reported model and configured reasoning effort", () => {
    render(
      <ModelRuntimeBar
        settings={settings}
        runtimeProvider="deepseek"
        runtimeModel="deepseek-v4-flash-202607"
      />,
    );

    expect(screen.getByText("DeepSeek")).toBeInTheDocument();
    expect(screen.getByText("deepseek-v4-flash-202607")).toBeInTheDocument();
    // The label and the effort live in separate elements, so each is matched
    // on its own text node.
    expect(screen.getByText(/Reasoning Effort/)).toBeInTheDocument();
    expect(screen.getByText("High")).toBeInTheDocument();
  });

  it("distinguishes explicit no-reasoning from the provider default", () => {
    render(
      <ModelRuntimeBar
        settings={{ ...settings, reasoning_effort: "none" }}
        runtimeModel="deepseek-v4-flash-202607"
      />,
    );

    expect(screen.getByText(/Reasoning Effort/)).toBeInTheDocument();
    expect(screen.getByText("None (explicit)")).toBeInTheDocument();
  });

  it("hides itself when the runtime identity matches the composer settings", () => {
    render(
      <ModelRuntimeBar
        settings={settings}
        runtimeProvider="deepseek"
        runtimeModel="deepseek-v4-flash"
        runtimeReasoningEffort="high"
      />,
    );

    expect(screen.queryByText("DeepSeek")).not.toBeInTheDocument();
    expect(screen.queryByText(/Reasoning Effort/)).not.toBeInTheDocument();
  });

  it("treats a vendor-prefixed runtime model as the same identity as the composer", () => {
    render(
      <ModelRuntimeBar
        settings={{ ...settings, provider: "custom", model_name: "deepseek-v4.1-flash-1017" }}
        runtimeProvider="custom"
        runtimeModel="deepseek-ai/deepseek-v4.1-flash-1017"
        runtimeReasoningEffort="high"
      />,
    );

    expect(screen.queryByText("deepseek-ai/deepseek-v4.1-flash-1017")).not.toBeInTheDocument();
    expect(screen.queryByText(/Reasoning Effort/)).not.toBeInTheDocument();
  });

  it("keeps only the effort note when the model matches but the effort differs", () => {
    render(
      <ModelRuntimeBar
        settings={settings}
        runtimeProvider="deepseek"
        runtimeModel="deepseek-v4-flash"
        runtimeReasoningEffort="low"
      />,
    );

    expect(screen.queryByText("DeepSeek")).not.toBeInTheDocument();
    expect(screen.queryByText("deepseek-v4-flash")).not.toBeInTheDocument();
    expect(screen.getByText(/Reasoning Effort/)).toBeInTheDocument();
    expect(screen.getByText("Low")).toBeInTheDocument();
  });

  it("labels the claude-cli xhigh level instead of falling back to the default", () => {
    render(
      <ModelRuntimeBar
        settings={settings}
        runtimeProvider="claude-cli"
        runtimeModel="claude-opus-5-5"
        runtimeReasoningEffort="xhigh"
      />,
    );

    expect(screen.getByText(/Reasoning Effort/)).toBeInTheDocument();
    expect(screen.getByText("Extra high")).toBeInTheDocument();
  });

  it("shows the persisted historical reasoning effort instead of current settings", () => {
    render(
      <ModelRuntimeBar
        settings={{ ...settings, reasoning_effort: "low" }}
        runtimeProvider="deepseek"
        runtimeModel="deepseek-v4-flash-202607"
        runtimeReasoningEffort="high"
      />,
    );

    expect(screen.getByText("High")).toBeInTheDocument();
    expect(screen.queryByText("Low")).not.toBeInTheDocument();
  });
});
