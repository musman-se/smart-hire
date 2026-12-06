import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../../api/client";
import type { Role, User } from "../../api/types";
import { AuthContext, type AuthContextValue } from "../../auth/context";
import { ErrorNotice, errorReference } from "./Notice";

const TRACE = "4bf92f3577b34da6a3ce929d0e0e4736";
const REQUEST = "513dd5d4-9c1e-4c6b-8f00-2a7d5f1e0b11";
const JAEGER = "http://localhost:16686";

const notFound = () => new ApiError(404, "not_found", "Job not found.", REQUEST, TRACE);

function signedInAs(role: Role): AuthContextValue {
  const user: User = { id: "u1", email: "sam@example.com", role, created_at: "" };
  return {
    state: { status: "signed-in", user },
    retry: vi.fn(),
    signIn: vi.fn(),
    adoptSession: vi.fn(),
    signOut: vi.fn(),
  };
}

function renderNotice(error: unknown, role?: Role) {
  const notice = <ErrorNotice error={error} />;
  return render(
    role ? <AuthContext.Provider value={signedInAs(role)}>{notice}</AuthContext.Provider> : notice,
  );
}

beforeEach(() => {
  vi.stubEnv("VITE_JAEGER_URL", JAEGER);
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("errorReference", () => {
  it("is code · short request id · whole trace id", () => {
    expect(errorReference(notFound())).toBe(`not_found · 513dd5d4 · ${TRACE}`);
  });

  it("leaves out whichever id the API did not send", () => {
    expect(errorReference(new ApiError(500, "internal_error", "Boom", REQUEST))).toBe(
      "internal_error · 513dd5d4",
    );
    expect(errorReference(new ApiError(500, "internal_error", "Boom", undefined, TRACE))).toBe(
      `internal_error · ${TRACE}`,
    );
  });

  it("is nothing without an id to quote, or for an error the API never sent", () => {
    expect(errorReference(new ApiError(503, "unavailable", "The API is not ready."))).toBeNull();
    expect(errorReference(new TypeError("Failed to fetch"))).toBeNull();
  });
});

describe("ErrorNotice", () => {
  it("shows the whole trace id in the reference", () => {
    const { container } = renderNotice(notFound(), "recruiter");
    expect(container).toHaveTextContent(`(not_found · 513dd5d4 · ${TRACE})`);
  });

  it.each(["error", "rule"] as const)(
    "announces what went wrong, not the ids, in a %s notice",
    (tone) => {
      const error =
        tone === "rule"
          ? new ApiError(409, "duplicate_application", "Already applied.", REQUEST, TRACE)
          : new ApiError(500, "internal_error", "Boom", REQUEST, TRACE);
      const { container } = renderNotice(error, "admin");
      const alert = screen.getByRole("alert");

      // Everything in the alert is read out when it appears: 32 hex digits are noise.
      expect(alert).toHaveTextContent(tone === "rule" ? "Already applied" : "Something went wrong");
      expect(alert).not.toHaveTextContent(TRACE);
      expect(alert).not.toHaveTextContent("513dd5d4");
      expect(alert).not.toHaveTextContent("View trace");
      // Still on screen, inside the notice, for anyone to quote or open.
      const notice = container.querySelector(".notice");
      expect(notice).toHaveTextContent(TRACE);
      expect(notice).toContainElement(screen.getByRole("link", { name: /view trace/i }));
      expect(screen.getByText(new RegExp(TRACE))).not.toHaveAttribute("aria-hidden");
    },
  );

  it("gives an admin a link to the trace in Jaeger, in a new tab", () => {
    renderNotice(notFound(), "admin");
    const link = screen.getByRole("link", { name: /view trace/i });
    expect(link).toHaveAttribute("href", `${JAEGER}/trace/${TRACE}`);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", expect.stringContaining("noopener"));
    expect(link).toHaveAccessibleName("View trace (opens in a new tab)");
  });

  it.each(["recruiter", "candidate"] as const)("gives a %s the reference but no link", (role) => {
    renderNotice(notFound(), role);
    expect(screen.getByText(new RegExp(TRACE))).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /view trace/i })).not.toBeInTheDocument();
  });

  it("offers no link when nobody is signed in, even outside any auth provider", () => {
    renderNotice(notFound());
    expect(screen.getByText(new RegExp(TRACE))).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("hides the link from an admin when the build does not know where Jaeger is", () => {
    vi.stubEnv("VITE_JAEGER_URL", "");
    renderNotice(notFound(), "admin");
    expect(screen.getByText(new RegExp(TRACE))).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /view trace/i })).not.toBeInTheDocument();
  });

  it("hides the link when the API traced nothing", () => {
    renderNotice(new ApiError(404, "not_found", "Job not found.", REQUEST), "admin");
    expect(screen.getByText("(not_found · 513dd5d4)")).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("shows no reference at all for an error that never reached the API", () => {
    renderNotice(new TypeError("Failed to fetch"), "admin");
    expect(screen.getByText("Could not reach the API")).toBeInTheDocument();
    expect(screen.queryByText(/·/)).not.toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("renders nothing without an error", () => {
    const { container } = renderNotice(null, "admin");
    expect(container).toBeEmptyDOMElement();
  });
});
