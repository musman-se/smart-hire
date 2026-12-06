import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { Readiness } from "../api/resources";
import { HealthBadge } from "./Layout";

const readiness = vi.hoisted(() => ({
  current: { data: undefined, isError: false, isLoading: true } as {
    data: Readiness | undefined;
    isError: boolean;
    isLoading: boolean;
  },
}));

vi.mock("../hooks/queries", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../hooks/queries")>()),
  useReadiness: () => readiness.current,
}));

function showBadge(data: Readiness) {
  readiness.current = { data, isError: false, isLoading: false };
  render(<HealthBadge />);
  return screen.getByRole("img");
}

describe("HealthBadge", () => {
  it("names dependencies the console has never heard of", () => {
    const badge = showBadge({
      status: "degraded",
      database: "reachable",
      temporal: "unreachable",
      redis: "reachable",
      events: "delayed",
      analytics: "reachable",
    });
    expect(badge).toHaveAccessibleName("API degraded · temporal down, events delayed");
    expect(badge).toHaveTextContent("Degraded");
  });

  it("lists whatever the API checked when all is well", () => {
    const badge = showBadge({
      status: "ok",
      database: "reachable",
      temporal: "reachable",
      redis: "reachable",
      events: "flowing",
    });
    expect(badge).toHaveAccessibleName("API ready · database · temporal · redis · events");
    expect(badge).toHaveTextContent("Online");
  });

  it("says it is checking before the first answer", () => {
    readiness.current = { data: undefined, isError: false, isLoading: true };
    render(<HealthBadge />);
    expect(screen.getByRole("img")).toHaveAccessibleName("Checking API…");
  });
});
