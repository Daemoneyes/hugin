/**
 * Hugin thin OMP Extension — registers `/hugin` (open Dashboard) and `/hugin status` (compact summary).
 */

import { spawn } from "node:child_process";

const HUGIN_URL = process.env.HUGIN_URL || "http://127.0.0.1:18765";

interface BoardCard {
  status?: string;
  overlap?: { resolved?: string | null } | null;
}

interface BoardState {
  cards?: BoardCard[];
}

interface CommandContext {
  ui?: {
    notify?: (message: string, level?: "info" | "warning" | "error") => void;
  };
}

interface ExtensionApi {
  registerCommand(
    name: string,
    def: { description: string; handler: (args: string, ctx: CommandContext) => Promise<void> },
  ): void;
}

async function fetchState(): Promise<BoardState | null> {
  try {
    const res = await fetch(`${HUGIN_URL}/api/state`, { signal: AbortSignal.timeout(1500) });
    if (!res.ok) return null;
    const raw: unknown = await res.json();
    if (raw && typeof raw === "object") {
      return raw as BoardState;
    }
    return null;
  } catch {
    return null;
  }
}

export default function registerHuginExtension(pi: ExtensionApi): void {
  pi.registerCommand("hugin", {
    description: "Open Hugin Dashboard (`/hugin`) or show board summary (`/hugin status`)",
    handler: async (args: string, ctx: CommandContext) => {
      const sub = (args || "").trim().toLowerCase();
      const state = await fetchState();

      if (sub === "status") {
        if (!state) {
          ctx.ui?.notify?.(`Hugin server not running at ${HUGIN_URL}. Run \`hugin serve --live\`.`, "warning");
          return;
        }
        const cards = state.cards ?? [];
        const pending = cards.filter((c) => c.status === "awaiting_approval").length;
        const running = cards.filter((c) => c.status === "running").length;
        const blocked = cards.filter((c) => c.status === "blocked").length;
        const overlaps = cards.filter((c) => c.overlap && !c.overlap.resolved).length;
        ctx.ui?.notify?.(
          `Hugin (${HUGIN_URL}) — 待批: ${pending} · Running: ${running} · Blocked: ${blocked} · ⚡重叠: ${overlaps}`,
          "info",
        );
        return;
      }

      if (!state) {
        try {
          const child = spawn("hugin", ["serve", "--live"], { detached: true, stdio: "ignore" });
          child.unref();
        } catch {
          // User can start manually if hugin is not on PATH
        }
      }

      const opener = process.env.TERN_PANE ? ["tern", "browser", "open", HUGIN_URL] : ["open", HUGIN_URL];
      try {
        const p = spawn(opener[0], opener.slice(1), { detached: true, stdio: "ignore" });
        p.unref();
        ctx.ui?.notify?.(`Opened Hugin Dashboard: ${HUGIN_URL}`, "info");
      } catch {
        ctx.ui?.notify?.(`Open Hugin Dashboard at ${HUGIN_URL}`, "info");
      }
    },
  });
}
