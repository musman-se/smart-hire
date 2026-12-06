/**
 * The API honours an incoming W3C `traceparent` (that is how one trace crosses services),
 * so the public edge must not pass a client's on. nginx.conf.template's `location /api/`
 * drops `traceparent`, `tracestate` and `baggage` by setting them to "". Lose those three
 * lines in a later rework of the block and a browser or script can choose its trace id
 * (joining the trace of another user's error notice), force its requests to be sampled
 * whatever the production ratio, or carry baggage into the workflow headers. Every other
 * test, backend included, stays green when that happens; this one fails.
 */

import { describe, expect, it } from "vitest";

import template from "../../nginx.conf.template?raw";

/** The body of the first `location <path> { … }` block, comments removed. */
function locationBlock(config: string, path: string): string {
  const code = config
    .split(/\r?\n/)
    .map((line) => line.replace(/#.*$/, ""))
    .join("\n");
  const start = code.indexOf(`location ${path} {`);
  if (start === -1) return "";
  let depth = 0;
  for (let i = code.indexOf("{", start); i < code.length; i++) {
    if (code[i] === "{") depth++;
    if (code[i] === "}" && --depth === 0) return code.slice(start, i + 1);
  }
  return "";
}

describe("nginx.conf.template, location /api/", () => {
  const block = locationBlock(template, "/api/");

  it("exists", () => {
    expect(block).toContain("proxy_pass");
  });

  it.each(["traceparent", "tracestate", "baggage"])(
    "drops a client's %s header before the API sees it",
    (header) => {
      expect(block).toMatch(new RegExp(`^\\s*proxy_set_header\\s+${header}\\s+"";`, "m"));
    },
  );
});
