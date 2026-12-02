import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { CursorPagination } from "./Pagination";

describe("CursorPagination", () => {
  it("steps with the cursors the page gave, and says what is shown without a total", async () => {
    const actor = userEvent.setup();
    const onNext = vi.fn();
    const onPrevious = vi.fn();
    render(
      <CursorPagination
        count={20}
        nextCursor="n"
        previousCursor="p"
        onNext={onNext}
        onPrevious={onPrevious}
        noun="jobs"
      />,
    );

    expect(screen.getByText("Showing 20 jobs")).toBeInTheDocument();
    await actor.click(screen.getByRole("button", { name: "Next page" }));
    await actor.click(screen.getByRole("button", { name: "Previous page" }));
    expect(onNext).toHaveBeenCalledWith("n");
    expect(onPrevious).toHaveBeenCalledWith("p");
  });

  it("disables a direction with no page", () => {
    render(
      <CursorPagination count={3} nextCursor={null} previousCursor={null} onNext={vi.fn()} onPrevious={vi.fn()} />,
    );

    expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  });

  it("hands a new page size to the caller, which returns the list to its first page", async () => {
    const actor = userEvent.setup();
    const onLimitChange = vi.fn();
    render(
      <CursorPagination
        count={20}
        nextCursor="n"
        previousCursor={null}
        onNext={vi.fn()}
        onPrevious={vi.fn()}
        limit={20}
        pageSizeOptions={[20, 50]}
        onLimitChange={onLimitChange}
      />,
    );

    await actor.selectOptions(screen.getByLabelText("Rows"), "50");
    expect(onLimitChange).toHaveBeenCalledWith(50);
  });
});
