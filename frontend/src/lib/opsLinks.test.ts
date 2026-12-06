import { afterEach, describe, expect, it, vi } from "vitest";

import { opsLinks, traceUrl, workflowUrl } from "./opsLinks";

const TRACE = "4bf92f3577b34da6a3ce929d0e0e4736";

const TOOLS = {
  grafana: "VITE_GRAFANA_URL",
  jaeger: "VITE_JAEGER_URL",
  prometheus: "VITE_PROMETHEUS_URL",
  mailpit: "VITE_MAILPIT_URL",
  rabbitmq: "VITE_RABBITMQ_UI_URL",
  kafkaUi: "VITE_KAFKA_UI_URL",
} as const;

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("opsLinks", () => {
  it.each(Object.entries(TOOLS))("leaves %s undefined when %s is unset or blank", (tool, name) => {
    vi.stubEnv(name, "");
    expect(opsLinks[tool as keyof typeof TOOLS]).toBeUndefined();
    vi.stubEnv(name, "   ");
    expect(opsLinks[tool as keyof typeof TOOLS]).toBeUndefined();
  });

  it.each(Object.entries(TOOLS))("reads %s from %s, without a trailing slash", (tool, name) => {
    vi.stubEnv(name, "http://localhost:1234/");
    expect(opsLinks[tool as keyof typeof TOOLS]).toBe("http://localhost:1234");
  });

  it("points Temporal at the local UI unless told otherwise", () => {
    vi.stubEnv("VITE_TEMPORAL_UI_URL", "");
    expect(opsLinks.temporal).toBe("http://localhost:8233");
    vi.stubEnv("VITE_TEMPORAL_UI_URL", "https://temporal.example.com/");
    expect(opsLinks.temporal).toBe("https://temporal.example.com");
  });
});

describe("traceUrl", () => {
  it("links a trace id to Jaeger's trace page", () => {
    vi.stubEnv("VITE_JAEGER_URL", "http://localhost:16686/");
    expect(traceUrl(TRACE)).toBe(`http://localhost:16686/trace/${TRACE}`);
  });

  it("gives no link when Jaeger is not configured", () => {
    vi.stubEnv("VITE_JAEGER_URL", "");
    expect(traceUrl(TRACE)).toBeUndefined();
  });

  it.each([null, undefined, "", "abc", TRACE.toUpperCase(), `${TRACE}0`, "../../admin"])(
    "gives no link for %j, which is not a trace id",
    (traceId) => {
      vi.stubEnv("VITE_JAEGER_URL", "http://localhost:16686");
      expect(traceUrl(traceId)).toBeUndefined();
    },
  );
});

describe("workflowUrl", () => {
  it("opens the run in the default namespace, encoding the id", () => {
    vi.stubEnv("VITE_TEMPORAL_UI_URL", "");
    expect(workflowUrl("publish-job:0193/abc")).toBe(
      "http://localhost:8233/namespaces/default/workflows/publish-job%3A0193%2Fabc",
    );
  });

  it("follows VITE_TEMPORAL_UI_URL", () => {
    vi.stubEnv("VITE_TEMPORAL_UI_URL", "https://temporal.example.com");
    expect(workflowUrl("w-1")).toBe("https://temporal.example.com/namespaces/default/workflows/w-1");
  });
});
