/**
 * Loaded by Hugin into interactive OMP workers: writes the outcome of each finished turn to
 * `--hugin-turn-report=<file>`, so the server learns about completion without reading the terminal.
 */

import { renameSync, writeFileSync } from "node:fs";

const REPORT_FLAG = "hugin-turn-report";

interface AssistantMessage {
  role: string;
  stopReason?: string;
  errorMessage?: string;
  content: { type: string; text?: string }[];
}

interface ExtensionApi {
  registerFlag(name: string, options: { type: "string"; description: string }): void;
  getFlag(name: string): boolean | string | undefined;
  on(event: "session_stop", handler: (event: { last_assistant_message?: AssistantMessage }) => void): void;
}

export default function reportHuginTurns(pi: ExtensionApi): void {
  pi.registerFlag(REPORT_FLAG, { type: "string", description: "File that receives the outcome of each finished turn" });

  // `session_stop` fires for the main agent only, once its background jobs are idle.
  pi.on("session_stop", (event) => {
    const target = pi.getFlag(REPORT_FLAG);
    const message = event.last_assistant_message;
    if (typeof target !== "string" || message?.role !== "assistant") return;
    const report = {
      stop_reason: message.stopReason ?? "stop",
      text: message.content.flatMap((block) => (block.type === "text" ? [block.text ?? ""] : [])).join("\n"),
      error: message.errorMessage ?? "",
    };
    writeFileSync(`${target}.tmp`, JSON.stringify(report));
    renameSync(`${target}.tmp`, target);
  });
}
