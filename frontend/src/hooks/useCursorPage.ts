import { useEffect } from "react";

import { ApiError } from "../api/client";
import type { CursorPage, PageCursor } from "../api/types";
import { urlParam } from "./useUrlState";

/**
 * Where a keyset-paginated list is, kept in one URL param: "" is the first page,
 * "after:<cursor>" or "before:<cursor>" any other. One param rather than two, so
 * useUrlState's `resetOnChange: "page"` sends a new filter back to page one.
 * Cursors are base64url, so they never contain the ":".
 */
export const pageParam = () => urlParam.string("", { history: "push" });

export const afterPosition = (cursor: string) => `after:${cursor}`;
export const beforePosition = (cursor: string) => `before:${cursor}`;

/** The request's `after` / `before` for a page param. Anything else is the first page. */
export function cursorOf(position: string): PageCursor {
  const at = position.indexOf(":");
  const token = position.slice(at + 1);
  if (at < 0 || !token) return {};
  const direction = position.slice(0, at);
  if (direction === "after") return { after: token };
  if (direction === "before") return { before: token };
  return {};
}

/**
 * Keeps a keyset page's URL honest, rewriting the current history entry (pushed, Back
 * would land on the stale URL and be corrected forward again):
 *
 * - A cursor that leads to an empty page — an old link, or every row past it gone from
 *   the filter — goes back to the first page, where the rows are. So does one the API
 *   refuses as malformed (422): a hand-edited link, or one from before a format change.
 * - Stepping back onto the first page drops the cursor. The URL is then the plain first
 *   page, which shows rows added since, rather than "everything before row X".
 *
 * Placeholder data is the page being left, so it is ignored until the new one arrives.
 */
export function useCanonicalPage(
  query: { data: CursorPage<unknown> | undefined; isPlaceholderData: boolean; error: unknown },
  position: string,
  setPosition: (position: string) => void,
) {
  const { data, isPlaceholderData, error } = query;
  const refused = error instanceof ApiError && error.status === 422;
  useEffect(() => {
    if (position === "") return;
    if (refused) {
      setPosition("");
      return;
    }
    if (!data || isPlaceholderData) return;
    if (data.items.length === 0 || data.previous_cursor === null) setPosition("");
  }, [data, isPlaceholderData, refused, position, setPosition]);
}
