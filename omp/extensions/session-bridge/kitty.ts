/**
 * Kitty terminal helpers for session-bridge.
 *
 * Checks Kitty availability via environment variables and focuses windows through
 * the host's asynchronous executor (pi.exec) so the TUI remains responsive.
 */

import { execSync } from "node:child_process";
import { existsSync } from "node:fs";

export interface KittyEnv {
  windowId: number;
  socketPath: string; // e.g. "unix:/tmp/kitty-5347"
  pid: number;
}

/**
 * Capture Kitty environment variables from process.env.
 * Returns null if not running inside Kitty (env vars missing).
 */
export function captureKittyEnv(): KittyEnv | null {
  const windowId = process.env.KITTY_WINDOW_ID;
  const socketPath = process.env.KITTY_LISTEN_ON;
  const pid = process.env.KITTY_PID;

  if (!windowId || !socketPath || !pid) {
    return null;
  }

  const idNum = parseInt(windowId, 10);
  const pidNum = parseInt(pid, 10);

  if (isNaN(idNum) || isNaN(pidNum)) {
    return null;
  }

  return {
    windowId: idNum,
    socketPath,
    pid: pidNum,
  };
}

/**
 * Check if the kitty binary is available and the given socket exists.
 */
export function isKittyAvailable(socketPath?: string): boolean {
  // Check kitty binary
  try {
    execSync("which kitty", { stdio: "pipe" });
  } catch {
    return false;
  }

  // Check socket if provided
  if (socketPath) {
    const rawPath = socketPath.replace(/^unix:/, "");
    if (!existsSync(rawPath)) {
      return false;
    }
  }

  return true;
}

export interface KittyExecResult {
  stdout: string;
  stderr: string;
  code: number;
  killed?: boolean;
}

export type KittyExecutor = (
  command: string,
  args: string[],
  options: { timeout: number },
) => Promise<KittyExecResult>;

/**
 * Report whether Kitty currently considers a specific nested terminal window focused.
 * Returns null when the remote-control response cannot establish the focus state.
 */
export async function queryKittyWindowFocused(
  executor: KittyExecutor,
  socketPath: string,
  windowId: number,
): Promise<boolean | null> {
  try {
    const result = await executor(
      "kitty",
      ["@", "--to", socketPath, "ls", "--match", `id:${windowId}`],
      { timeout: 5000 },
    );
    if (result.killed || result.code !== 0) return null;

    const osWindows: unknown = JSON.parse(result.stdout);
    if (!Array.isArray(osWindows)) return null;
    for (const osWindow of osWindows) {
      if (osWindow === null || typeof osWindow !== "object") continue;
      const osRecord = osWindow as Record<string, unknown>;
      if (!Array.isArray(osRecord.tabs)) continue;
      for (const tab of osRecord.tabs) {
        if (tab === null || typeof tab !== "object") continue;
        const tabRecord = tab as Record<string, unknown>;
        if (!Array.isArray(tabRecord.windows)) continue;
        for (const window of tabRecord.windows) {
          if (window === null || typeof window !== "object") continue;
          const windowRecord = window as Record<string, unknown>;
          if (windowRecord.id !== windowId) continue;
          const focusChain = [osRecord.is_focused, tabRecord.is_focused, windowRecord.is_focused];
          if (focusChain.some((focused) => focused === false)) return false;
          return focusChain.every((focused) => focused === true) ? true : null;
        }
      }
    }
    return null;
  } catch {
    return null;
  }
}

function normalizeError(value: unknown): string {
  const message = String(value ?? "").replace(/\s+/g, " ").trim();
  return message || "Unknown error";
}

interface FocusCommandResult {
  success: boolean;
  error?: string;
  timedOut?: boolean;
}

async function runFocusCommand(
  executor: KittyExecutor,
  socketPath: string,
  args: string[],
  label: string,
): Promise<FocusCommandResult> {
  try {
    const result = await executor("kitty", ["@", "--to", socketPath, ...args], { timeout: 5000 });

    if (result.killed) {
      return { success: false, error: `${label} timed out`, timedOut: true };
    }
    if (result.code !== 0) {
      const output = normalizeError(result.stderr || result.stdout);
      return { success: false, error: `${label} failed (exit ${result.code}): ${output}` };
    }
    return { success: true };
  } catch (err) {
    const message = err instanceof Error ? err.message : err;
    return { success: false, error: `${label} failed: ${normalizeError(message)}` };
  }
}

/** Focus a specific Kitty window through the host's non-blocking executor. */
export async function focusKittyWindow(
  executor: KittyExecutor,
  socketPath: string,
  windowId: number,
): Promise<{ success: boolean; error?: string }> {
  const args = ["focus-window", "--match", `id:${windowId}`];
  const matched = await runFocusCommand(executor, socketPath, args, "Focus command");
  if (matched.success || !matched.timedOut) return matched;

  // Retry only a transient timeout, and never focus an unspecified window.
  const retried = await runFocusCommand(executor, socketPath, args, "Focus retry command");
  return retried.success ? { success: true } : { success: false, error: retried.error };
}
