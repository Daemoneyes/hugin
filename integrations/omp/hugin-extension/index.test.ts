import { describe, expect, test } from "bun:test";

import {
  cappedBackoff,
  detectAttentionTransitions,
  extractCreatedCardIds,
  parseSseFrames,
} from "./index";

describe("Hugin OMP watch helpers", () => {
  test("filters cards and target attention states", () => {
    const previous = {
      cards: [{ id: "HUG-1", status: "running", version: 1 }],
    };
    const current = {
      cards: [
        { id: "HUG-1", status: "needs_review", version: 2, title: "Review" },
        { id: "HUG-2", status: "running", version: 1, title: "Ignore" },
        { id: "HUG-3", status: "done", version: 3, title: "Done" },
      ],
    };

    expect(detectAttentionTransitions(previous, current, new Set(["HUG-1"]), false, new Set())).toEqual([
      { cardId: "HUG-1", fromStatus: "running", toStatus: "needs_review", title: "Review", version: 2, summary: "" },
    ]);

    expect(detectAttentionTransitions(previous, current, new Set(), true, new Set()).map((item) => item.cardId)).toEqual([
      "HUG-1",
      "HUG-3",
    ]);
  });

  test("deduplicates duplicate card version and state frames", () => {
    const seen = new Set<string>();
    const previous = { cards: [{ id: "HUG-4", status: "running", version: 4 }] };
    const current = { cards: [{ id: "HUG-4", status: "blocked", version: 5, title: "Blocked" }] };

    const first = detectAttentionTransitions(previous, current, new Set(["HUG-4"]), false, seen);
    const duplicate = detectAttentionTransitions(previous, current, new Set(["HUG-4"]), false, seen);

    expect(first).toHaveLength(1);
    expect(duplicate).toHaveLength(0);
  });

  test("extracts only the payload card ID from MCP text and structured details", () => {
    expect(extractCreatedCardIds({ card: { id: "HUG-5" }, depends_on_ids: ["HUG-1"], description: "Fix GLCP-123" })).toEqual(["HUG-5"]);
    expect(extractCreatedCardIds([{ type: "text", text: '{"card":{"id":"HUGIN-36"},"depends_on_ids":["HUG-1"],"description":"UTF-8"}' }])).toEqual(["HUGIN-36"]);
    expect(extractCreatedCardIds({ card: { id: "HUG-5", description: "GLCP-123" }, depends_on_ids: ["HUG-1"] })).toEqual(["HUG-5"]);
    expect(extractCreatedCardIds({ description: "GLCP-123" })).toEqual([]);
  });

  test("watch callback source re-checks autoWatchBlocked after pending fetch", async () => {
    const source = await Bun.file(new URL("./index.ts", import.meta.url)).text();
    expect(source).toContain("void fetchState().then((state) => {");
    expect(source).toContain("if (autoWatchBlocked) return;");
  });

  test("parses SSE frames across chunk boundaries", () => {
    const first = parseSseFrames("event: state\ndata: ");
    expect(first.frames).toEqual([]);

    const second = parseSseFrames(`${first.rest}{"toast":"changed"}\n\n: keepalive\n\n`);
    expect(second.frames).toEqual([{ event: "state", data: '{"toast":"changed"}' }]);
  });

  test("caps reconnect backoff", () => {
    expect(cappedBackoff(0)).toBe(1_000);
    expect(cappedBackoff(1)).toBe(2_000);
    expect(cappedBackoff(5)).toBe(30_000);
    expect(cappedBackoff(20)).toBe(30_000);
  });
});
