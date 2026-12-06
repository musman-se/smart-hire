/**
 * Reading /health/ready for the header's health badge — pure, so it is tested without
 * rendering the shell.
 *
 * The badge does not know the list of dependencies. The API decides what readiness
 * reports on (database, temporal and redis today; the event backbone and analytics
 * join later), and every key other than `status` and `detail` is one of them. A new
 * dependency shows up here without a console release.
 */

import type { Readiness } from "../api/resources";

/** The values that mean a dependency is not doing its job. "delayed" is the event
 * backbone's word for events piling up rather than the whole thing being gone. */
const PROBLEM_STATES = ["unreachable", "delayed"] as const;

export type ProblemState = (typeof PROBLEM_STATES)[number];

export interface ReadinessProblem {
  name: string;
  state: ProblemState;
}

/** Keys of the readiness body that are not a dependency: the verdict, and the database
 * failure's exception name. */
const NOT_A_DEPENDENCY = new Set(["status", "detail"]);

function isProblem(value: string): value is ProblemState {
  return (PROBLEM_STATES as readonly string[]).includes(value);
}

/** Every dependency the API reported on, in the order it reported them. */
export function readinessDependencies(readiness: Readiness): string[] {
  return Object.keys(readiness).filter((key) => !NOT_A_DEPENDENCY.has(key));
}

/** The dependencies in trouble, in the order the API reported them. */
export function readinessProblems(readiness: Readiness): ReadinessProblem[] {
  return readinessDependencies(readiness).flatMap((name) => {
    const state = readiness[name];
    return state !== undefined && isProblem(state) ? [{ name, state }] : [];
  });
}

/** "temporal down", "events delayed". */
function describeProblem({ name, state }: ReadinessProblem): string {
  return `${name} ${state === "unreachable" ? "down" : "delayed"}`;
}

export type HealthState = "checking" | "down" | "degraded" | "up";

export interface HealthSummary {
  state: HealthState;
  /** The whole story, for the tooltip and screen readers. */
  label: string;
  /** One word, beside the dot on wide screens. */
  short: string;
}

/**
 * What the badge says. Degraded when the API says so or any dependency is in trouble —
 * a 503 for the database still answers, so it is degraded rather than unreachable.
 */
export function summarizeReadiness({
  data,
  isError,
  isLoading,
}: {
  data: Readiness | undefined;
  isError: boolean;
  isLoading: boolean;
}): HealthSummary {
  if (isLoading) return { state: "checking", label: "Checking API…", short: "Checking" };
  if (isError || !data) return { state: "down", label: "API unreachable", short: "Offline" };

  const problems = readinessProblems(data);
  if (data.status === "degraded" || problems.length > 0) {
    const detail = problems.length > 0 ? ` · ${problems.map(describeProblem).join(", ")}` : "";
    return { state: "degraded", label: `API degraded${detail}`, short: "Degraded" };
  }

  const dependencies = readinessDependencies(data);
  return {
    state: "up",
    label: ["API ready", ...dependencies].join(" · "),
    short: "Online",
  };
}
