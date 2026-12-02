import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import type { CursorPage } from "../api/types";
import { afterPosition, beforePosition, cursorOf, useCanonicalPage } from "./useCursorPage";

const page = (
  items: unknown[],
  cursors: Partial<Pick<CursorPage<unknown>, "next_cursor" | "previous_cursor">> = {},
): CursorPage<unknown> => ({
  items,
  limit: 20,
  next_cursor: null,
  previous_cursor: null,
  ...cursors,
});

describe("cursorOf", () => {
  it("reads the page param as the request's after or before", () => {
    expect(cursorOf("")).toEqual({});
    expect(cursorOf(afterPosition("abc"))).toEqual({ after: "abc" });
    expect(cursorOf(beforePosition("abc"))).toEqual({ before: "abc" });
  });

  it("treats anything it did not write as the first page", () => {
    // A hand-edited or truncated link must not send a malformed request.
    for (const raw of ["abc", "after:", "sideways:abc", ":abc"]) {
      expect(cursorOf(raw)).toEqual({});
    }
  });
});

describe("useCanonicalPage", () => {
  function setup(
    query: { data: CursorPage<unknown> | undefined; isPlaceholderData: boolean; error?: unknown },
    position: string,
  ) {
    const setPosition = vi.fn();
    renderHook(() => useCanonicalPage({ error: null, ...query }, position, setPosition));
    return setPosition;
  }

  it("sends an empty page reached by a cursor back to the first page", () => {
    expect(setup({ data: page([]), isPlaceholderData: false }, afterPosition("gone"))).toHaveBeenCalledWith("");
  });

  it("drops the cursor once stepping back reaches the first page", () => {
    const first = page(["a"], { next_cursor: "n" });
    expect(setup({ data: first, isPlaceholderData: false }, beforePosition("b"))).toHaveBeenCalledWith("");
  });

  it("leaves a middle page, and the plain first page, alone", () => {
    const middle = page(["a"], { next_cursor: "n", previous_cursor: "p" });
    expect(setup({ data: middle, isPlaceholderData: false }, afterPosition("x"))).not.toHaveBeenCalled();
    expect(setup({ data: page([]), isPlaceholderData: false }, "")).not.toHaveBeenCalled();
  });

  it("sends a cursor the API refuses back to the first page, but not other failures", () => {
    const refused = new ApiError(422, "validation_error", "Not a cursor this API issued.");
    const down = new ApiError(503, "unavailable", "Try again.");
    expect(setup({ data: undefined, isPlaceholderData: false, error: refused }, afterPosition("x"))).toHaveBeenCalledWith("");
    expect(setup({ data: undefined, isPlaceholderData: false, error: down }, afterPosition("x"))).not.toHaveBeenCalled();
    // Already on the first page: nothing to go back to, so no loop.
    expect(setup({ data: undefined, isPlaceholderData: false, error: refused }, "")).not.toHaveBeenCalled();
  });

  it("ignores the page being left while the next one loads", () => {
    // Clicking Next from page one: page one, with no previous page, stands in for a moment.
    const first = page(["a"], { next_cursor: "n" });
    expect(setup({ data: first, isPlaceholderData: true }, afterPosition("n"))).not.toHaveBeenCalled();
  });
});
