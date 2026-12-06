import { describe, expect, it } from "vitest";

import type { Readiness } from "../api/resources";
import { readinessDependencies, readinessProblems, summarizeReadiness } from "./health";

const ALL_WELL: Readiness = {
  status: "ok",
  database: "reachable",
  temporal: "reachable",
  redis: "reachable",
};

const answered = (data: Readiness) => ({ data, isError: false, isLoading: false });

describe("readinessProblems", () => {
  it("is empty when every dependency is reachable", () => {
    expect(readinessProblems(ALL_WELL)).toEqual([]);
  });

  it("names dependencies it has never heard of, in the order the API sent them", () => {
    const readiness: Readiness = {
      status: "degraded",
      database: "reachable",
      events: "delayed",
      analytics: "unreachable",
      redis: "reachable",
    };
    expect(readinessProblems(readiness)).toEqual([
      { name: "events", state: "delayed" },
      { name: "analytics", state: "unreachable" },
    ]);
  });

  it("ignores the verdict and the database failure's detail", () => {
    const readiness: Readiness = {
      status: "degraded",
      database: "unreachable",
      detail: "unreachable", // an exception name, never a dependency — whatever it says
    };
    expect(readinessProblems(readiness)).toEqual([{ name: "database", state: "unreachable" }]);
    expect(readinessDependencies(readiness)).toEqual(["database"]);
  });

  it("treats a state it does not know, such as 'flowing', as fine", () => {
    expect(readinessProblems({ ...ALL_WELL, events: "flowing" })).toEqual([]);
  });
});

describe("summarizeReadiness", () => {
  it("names every dependency when all is well", () => {
    expect(summarizeReadiness(answered({ ...ALL_WELL, events: "flowing" }))).toEqual({
      state: "up",
      label: "API ready · database · temporal · redis · events",
      short: "Online",
    });
  });

  it("says which dependencies are down and which are delayed", () => {
    const summary = summarizeReadiness(
      answered({ ...ALL_WELL, status: "degraded", temporal: "unreachable", events: "delayed" }),
    );
    expect(summary).toEqual({
      state: "degraded",
      label: "API degraded · temporal down, events delayed",
      short: "Degraded",
    });
  });

  it("reads the database's 503 as degraded, naming the database", () => {
    const summary = summarizeReadiness(
      answered({ status: "degraded", database: "unreachable", detail: "OperationalError" }),
    );
    expect(summary.state).toBe("degraded");
    expect(summary.label).toBe("API degraded · database down");
  });

  it("trusts a degraded verdict even when no dependency is named", () => {
    expect(summarizeReadiness(answered({ status: "degraded" })).label).toBe("API degraded");
  });

  it("is checking while loading, and offline when the API did not answer", () => {
    expect(summarizeReadiness({ data: undefined, isError: false, isLoading: true })).toMatchObject({
      state: "checking",
      short: "Checking",
    });
    expect(summarizeReadiness({ data: undefined, isError: true, isLoading: false })).toEqual({
      state: "down",
      label: "API unreachable",
      short: "Offline",
    });
  });
});
