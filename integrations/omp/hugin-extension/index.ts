/**
 * Hugin thin OMP Extension — registers `/hugin` (open Dashboard) and `/hugin status` (compact summary).
 */

import { execFile, spawn } from "node:child_process";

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

/** Start the server detached and wait until it answers, so the dashboard never loads a dead port. */
async function startServer(): Promise<boolean> {
  const child = spawn("hugin", ["serve", "--live"], { detached: true, stdio: "ignore" });
  // A missing `hugin` binary is reported here; unhandled, it would crash the host.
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
    // `tern browser` explains failures as JSON on stdout.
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
  // Blocks opened through automation stay script-driven until released to the user.
  await run("tern", ["browser", JSON.stringify({ op: "release", block: ok.block })]);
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
}
