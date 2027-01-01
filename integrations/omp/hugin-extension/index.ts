/**
 * Hugin thin OMP Extension — dashboard command plus session-scoped card attention watch.
 */

import { execFile, spawn } from "node:child_process";

const HUGIN_URL = process.env.HUGIN_URL || "http://127.0.0.1:18765";
const TERMINAL_STATES: Record<string, true> = {
  needs_review: true,
  blocked: true,
  done: true,
  resolving_conflict: true,
};
const RECONNECT_INITIAL_MS = 1_000;
const RECONNECT_MAX_MS = 30_000;

interface BoardCard {
  id?: string;
  status?: string;
  version?: number;
  title?: string;
  blocked_reason?: string;
  status_changed_at?: number;
}

interface BoardState {
  cards?: BoardCard[];
}

interface CommandContext {
  ui?: {
    notify?: (message: string, level?: "info" | "warning" | "error") => void;
  };
}

interface ToolResultEvent {
  type: "tool_result";
  toolName: string;
  toolCallId: string;
  input: unknown;
  content: unknown;
  details?: unknown;
  isError?: boolean;
}

interface CustomMessage {
  customType: string;
  content: string;
  display: boolean;
  details: Record<string, unknown>;
  attribution: "agent";
}

interface ExtensionApi {
  registerCommand(
    name: string,
    def: { description: string; handler: (args: string, ctx: CommandContext) => Promise<void> },
  ): void;
  on(
    event: "tool_result",
    handler: (event: ToolResultEvent, ctx: CommandContext) => Promise<void> | void,
  ): void;
  on(
    event: "session_shutdown",
    handler: (event: unknown, ctx: CommandContext) => Promise<void> | void,
  ): void;
  sendMessage(message: CustomMessage, options?: { deliverAs?: "steer" | "followUp" | "nextTurn"; triggerTurn?: boolean }): void;
}

export interface AttentionTransition {
  cardId: string;
  fromStatus?: string;
  toStatus: string;
  title: string;
  version?: number;
  summary: string;
}

export function cappedBackoff(attempt: number, initialMs = RECONNECT_INITIAL_MS, maxMs = RECONNECT_MAX_MS): number {
  const exponent = Math.max(0, attempt);
  return Math.min(maxMs, initialMs * 2 ** exponent);
}

export function parseSseFrames(buffer: string): { rest: string; frames: Array<{ event: string; data: string }> } {
  const normalized = buffer.replace(/\r\n/g, "\n");
  const blocks = normalized.split("\n\n");
  const rest = blocks.pop() ?? "";
  const frames: Array<{ event: string; data: string }> = [];
  for (const block of blocks) {
    let event = "message";
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      if (line.startsWith("event:")) event = line.slice(6).trim();
      if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
    }
    if (data.length > 0) frames.push({ event, data: data.join("\n") });
  }
  return { rest, frames };
}

export function detectAttentionTransitions(
  previous: BoardState,
  current: BoardState,
  watchedCards: ReadonlySet<string>,
  watchAll: boolean,
  seen: Set<string>,
): AttentionTransition[] {
  const previousCards = new Map((previous.cards ?? []).map((card) => [card.id ?? "", card]));
  const transitions: AttentionTransition[] = [];

  for (const card of current.cards ?? []) {
    const cardId = card.id;
    if (!cardId || (!watchAll && !watchedCards.has(cardId))) continue;
    const toStatus = card.status;
    if (!toStatus || !TERMINAL_STATES[toStatus]) continue;

    const oldStatus = previousCards.get(cardId)?.status;
    if (oldStatus === toStatus) continue;

    const version = typeof card.version === "number" ? card.version : undefined;
    const key = `${cardId}:${version ?? "na"}:${toStatus}`;
    if (seen.has(key)) continue;
    seen.add(key);

    transitions.push({
      cardId,
      fromStatus: oldStatus,
      toStatus,
      title: card.title ?? cardId,
      version,
      summary: card.blocked_reason ?? "",
    });
  }
  return transitions;
}

export function extractCreatedCardIds(value: unknown): string[] {
  const findCardId = (payload: unknown): string | null => {
    if (!payload || typeof payload !== "object") return null;
    const record = payload as Record<string, unknown>;
    const card = record.card;
    if (!card || typeof card !== "object") return null;
    const id = (card as Record<string, unknown>).id;
    return typeof id === "string" && id ? id : null;
  };

  const visit = (item: unknown): void => {
    if (typeof item === "string") {
      try {
        const payload = JSON.parse(item);
        const id = findCardId(payload);
        if (id) ids.add(id);
      } catch {}
      return;
    }
    if (Array.isArray(item)) {
      for (const child of item) visit(child);
      return;
    }
    const id = findCardId(item);
    if (id) {
      ids.add(id);
      return;
    }
    if (item && typeof item === "object") {
      const record = item as Record<string, unknown>;
      if (typeof record.text === "string") visit(record.text);
    }
  };

  const ids = new Set<string>();
  visit(value);
  return [...ids];
}

async function fetchState(): Promise<BoardState | null> {
  try {
    const res = await fetch(`${HUGIN_URL}/api/state`, { signal: AbortSignal.timeout(1500) });
    if (!res.ok) return null;
    const raw: unknown = await res.json();
    if (raw && typeof raw === "object") return raw as BoardState;
    return null;
  } catch {
    return null;
  }
}

/** Start the server detached and wait until it answers, so the dashboard never loads a dead port. */
async function startServer(): Promise<boolean> {
  const child = spawn("hugin", ["serve", "--live"], { detached: true, stdio: "ignore" });
  child.on("error", () => {});
  child.unref();
  for (let attempt = 0; attempt < 20; attempt++) {
    await Bun.sleep(250);
    if (await fetchState()) return true;
  }
  return false;
}

function run(file: string, args: string[]): Promise<string> {
  const { promise, resolve, reject } = Promise.withResolvers<string>();
  execFile(file, args, { timeout: 10_000 }, (error, stdout) => {
    if (error) reject(new Error(stdout.trim() || error.message));
    else resolve(stdout);
  });
  return promise;
}

/** Open the dashboard: docked beside this pane in Tern's built-in browser, else the system browser. */
async function openDashboard(): Promise<void> {
  const pane = process.env.TERN_PANE;
  if (!pane) {
    await run("open", [HUGIN_URL]);
    return;
  }
  const op = { op: "open", owner: Number(pane), url: HUGIN_URL, how: "beside" };
  const { ok } = JSON.parse(await run("tern", ["browser", JSON.stringify(op)])) as { ok: { block: number } };
  await run("tern", ["browser", JSON.stringify({ op: "release", block: ok.block })]);
}

export default function registerHuginExtension(pi: ExtensionApi): void {
  type WatchMode = "off" | "cards" | "all";
  let watchMode: WatchMode = "off";
  const watchedCards = new Set<string>();
  const seenTransitions = new Set<string>();
  let previousState: BoardState = { cards: [] };
  let abortController: AbortController | null = null;
  let reconnectTimer: NodeJS.Timeout | number | null = null;
  let reconnectAttempt = 0;
  let autoWatchBlocked = false;
  let connectionGeneration = 0;

  const stopSse = (): void => {
    watchMode = "off";
    autoWatchBlocked = true;
    watchedCards.clear();
    seenTransitions.clear();
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    connectionGeneration++;
    if (abortController) {
      abortController.abort();
      abortController = null;
    }
  };

  const wakeForTransitions = (transitions: AttentionTransition[]): void => {
    for (const transition of transitions) {
      const reason = transition.summary ? ` — ${transition.summary}` : "";
      const message: CustomMessage = {
        customType: "hugin-card-attention",
        content: `Hugin card ${transition.cardId} transitioned to ${transition.toStatus}: ${transition.title}${reason}`,
        display: true,
        details: {
          card_id: transition.cardId,
          from_status: transition.fromStatus,
          to_status: transition.toStatus,
          title: transition.title,
          version: transition.version,
        },
        attribution: "agent",
      };
      try {
        pi.sendMessage(message, { deliverAs: "followUp", triggerTurn: true });
      } catch (error) {
        const reasonText = error instanceof Error ? error.message : String(error);
        console.error(`[hugin] Could not deliver card wakeup: ${reasonText}`);
      }
    }
  };

  const refreshAndDetect = async (): Promise<void> => {
    const current = await fetchState();
    if (!current) return;
    const watchAll = watchMode === "all";
    if (watchMode === "off") return;
    const transitions = detectAttentionTransitions(previousState, current, watchedCards, watchAll, seenTransitions);
    previousState = current;
    wakeForTransitions(transitions);
  };

  const scheduleReconnect = (): void => {
    if (watchMode === "off" || reconnectTimer) return;
    const delay = cappedBackoff(reconnectAttempt++);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      void connectSse();
    }, delay);
  };

  const connectSse = async (): Promise<void> => {
    if (watchMode === "off") return;
    if (abortController) abortController.abort();

    const generation = ++connectionGeneration;
    const controller = new AbortController();
    abortController = controller;

    try {
      const response = await fetch(`${HUGIN_URL}/api/events`, {
        headers: { Accept: "text/event-stream" },
        signal: controller.signal,
      });
      if (generation !== connectionGeneration) return;
      if (!response.ok) throw new Error(`SSE returned HTTP ${response.status}`);
      if (!response.body) throw new Error("SSE response has no body");

      reconnectAttempt = 0;
      await refreshAndDetect();

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let rest = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (generation !== connectionGeneration) break;
        rest += decoder.decode(value, { stream: true });
        const parsed = parseSseFrames(rest);
        rest = parsed.rest;
        for (const frame of parsed.frames) {
          if (frame.event === "state") await refreshAndDetect();
        }
      }
    } catch (error) {
      if (generation !== connectionGeneration) return;
      const reason = error instanceof Error ? error.message : String(error);
      console.error(`[hugin] SSE watch disconnected: ${reason}`);
    } finally {
      if (generation === connectionGeneration && abortController === controller) abortController = null;
      if (generation === connectionGeneration) scheduleReconnect();
    }
  };

  const startWatching = (mode: "cards" | "all", cardIds: string[] = []): void => {
    watchMode = mode;
    autoWatchBlocked = false;
    if (mode === "cards") {
      for (const cardId of cardIds) watchedCards.add(cardId);
    }
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    void connectSse();
  };

  pi.registerCommand("hugin", {
    description: "Open Hugin; use `/hugin status`, `/hugin watch <CARD-ID...|all|off|status>`",
    handler: async (args: string, ctx: CommandContext) => {
      const sub = (args || "").trim();
      const subLower = sub.toLowerCase();

      if (subLower === "watch status") {
        const ids = [...watchedCards].sort();
        ctx.ui?.notify?.(
          `Hugin watch: ${watchMode}${watchMode === "cards" && ids.length ? ` · Cards: ${ids.join(", ")}` : watchMode === "all" ? " · Cards: all" : ""}`,
          "info",
        );
        return;
      }

      if (subLower === "watch off") {
        stopSse();
        ctx.ui?.notify?.("Hugin watch stopped and cleared.", "info");
        return;
      }

      if (subLower.startsWith("watch ")) {
        const remainder = sub.slice("watch ".length).trim();
        if (!remainder) {
          ctx.ui?.notify?.("Usage: /hugin watch <CARD-ID...|all|off|status>", "warning");
          return;
        }

        const state = await fetchState();
        if (!state) {
          ctx.ui?.notify?.(`Hugin server is unreachable at ${HUGIN_URL}. No watch subscription was started.`, "error");
          return;
        }

        previousState = state;
        seenTransitions.clear();
        if (remainder.toLowerCase() === "all") {
          startWatching("all");
          ctx.ui?.notify?.("Hugin watch started: all cards.", "info");
          return;
        }

        const cardIds = remainder.split(/\s+/).map((cardId) => cardId.trim()).filter(Boolean);
        if (cardIds.length === 0) {
          ctx.ui?.notify?.("Usage: /hugin watch <CARD-ID...|all|off|status>", "warning");
          return;
        }
        startWatching("cards", cardIds);
        ctx.ui?.notify?.(`Hugin watch started: ${cardIds.join(", ")}.`, "info");
        return;
      }

      if (subLower === "status") {
        const state = await fetchState();
        if (!state) {
          ctx.ui?.notify?.(`Hugin server not running at ${HUGIN_URL}. Run \`hugin serve --live\`.`, "warning");
          return;
        }
        const cards = state.cards ?? [];
        const pending = cards.filter((c) => c.status === "awaiting_approval").length;
        const running = cards.filter((c) => c.status === "running").length;
        const blocked = cards.filter((c) => c.status === "blocked").length;
        const review = cards.filter((c) => c.status === "needs_review").length;
        ctx.ui?.notify?.(
          `Hugin (${HUGIN_URL}) — Pending: ${pending} · Running: ${running} · Review: ${review} · Blocked: ${blocked}`,
          "info",
        );
        return;
      }

      const state = await fetchState();
      if (!state && !(await startServer())) {
        ctx.ui?.notify?.(`Hugin server did not start at ${HUGIN_URL}. Run \`hugin serve --live\`.`, "error");
        return;
      }

      try {
        await openDashboard();
        ctx.ui?.notify?.(`Opened Hugin Dashboard: ${HUGIN_URL}`, "info");
      } catch (error) {
        const reason = error instanceof Error ? error.message : String(error);
        ctx.ui?.notify?.(`Could not open ${HUGIN_URL}: ${reason}`, "error");
      }
    },
  });

  pi.on("tool_result", (event) => {
    if (event.isError) return;
    if (event.toolName !== "board_create_card" && event.toolName !== "mcp__hugin_board_create_card") return;

    const cardIds = new Set([
      ...extractCreatedCardIds(event.content),
      ...extractCreatedCardIds(event.details),
    ]);
    if (cardIds.size === 0) return;

    if (watchMode === "off") {
      if (autoWatchBlocked) return;
      void fetchState().then((state) => {
        if (autoWatchBlocked) return;
        if (!state) return;
        for (const cardId of cardIds) watchedCards.add(cardId);
        previousState = state;
        seenTransitions.clear();
        startWatching("cards", [...cardIds]);
      });
    } else {
      for (const cardId of cardIds) watchedCards.add(cardId);
      if (watchMode === "cards" && !abortController && !reconnectTimer) startWatching("cards");
    }
  });

  pi.on("session_shutdown", () => {
    stopSse();
  });
}
