/**
 * session-bridge - Inter-session awareness and switching for omp (Oh My Pi).
 *
 * /sheesh command: lists all omp sessions across Kitty windows and jumps
 * to the selected one. Session counts shown in a native below-editor widget.
 *
 * Architecture:
 *   - Each session writes ~/.omp/agent/session-bridge/<pid>.json on state changes
 *   - /sheesh reads all files, cleans up stale, shows a select dialog
 *   - Kitty focus via the asynchronous executor (pi.exec)
 */

import { basename, join } from "node:path";
import { mkdirSync, watch } from "node:fs";
import type { FSWatcher } from "node:fs";
import { homedir } from "node:os";
import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import type { MenuEntry, SessionState, SessionStateFile } from "./types.js";
import { writeStateFile, removeStateFile, readAllStateFiles } from "./state.js";
import { buildMenuEntries } from "./menu.js";
import { captureKittyEnv, focusKittyWindow, queryKittyWindowFocused } from "./kitty.js";

const WIDGET_KEY = "session-bridge";
const SESSIONS_DIR = join(homedir(), ".omp", "agent", "session-bridge");
const FOCUS_POLL_MS = 1_000;
const FOCUS_CONFIRM_MS = 100;
const DEBOUNCE_MS = 250;
const SWEEP_INTERVAL_MS = 5_000;
const WORKING_WATCHDOG_MS = 30_000;

/** Emoji per session state. */
const STATE_ICON: Record<SessionState, string> = {
  waiting: "🔔",
  working: "🚀",
  idle: "💤",
};

/** Only the process's root session may publish its PID-scoped bridge state. */
let _rootSessionRegistered = false;

export interface BridgeDeps {
  sessionsDir: string;
  sweepIntervalMs: number;
  debounceMs: number;
  focusPollMs: number;
  focusConfirmMs: number;
  workingWatchdogMs: number;
  captureKittyEnv: typeof captureKittyEnv;
  queryKittyWindowFocused: typeof queryKittyWindowFocused;
  focusKittyWindow: typeof focusKittyWindow;
  readAllStateFiles: (cleanupStale?: boolean) => SessionStateFile[];
  writeStateFile: (state: SessionStateFile) => void;
  removeStateFile: (pid: number) => void;
  buildMenuEntries: () => MenuEntry[];
  watchDir: typeof watch;
  registerProcessHandlers: boolean;
}

export function stateForToolLifecycle(event: {
  type: "tool_call" | "tool_result";
  toolName: string;
}): SessionState | null {
  if (event.toolName !== "ask") return null;
  return event.type === "tool_call" ? "waiting" : "working";
}

function unrefHandle(handle: unknown): void {
  if (handle && typeof handle === "object" && "unref" in handle) {
    const fn = (handle as { unref?: () => void }).unref;
    if (typeof fn === "function") fn.call(handle);
  }
}

export function registerSessionBridge(pi: ExtensionAPI, overrides: Partial<BridgeDeps> = {}): void {
  const sessionsDir = overrides.sessionsDir ?? SESSIONS_DIR;
  const sweepIntervalMs = overrides.sweepIntervalMs ?? SWEEP_INTERVAL_MS;
  const debounceMs = overrides.debounceMs ?? DEBOUNCE_MS;
  const focusPollMs = overrides.focusPollMs ?? FOCUS_POLL_MS;
  const focusConfirmMs = overrides.focusConfirmMs ?? FOCUS_CONFIRM_MS;
  const workingWatchdogMs = overrides.workingWatchdogMs ?? WORKING_WATCHDOG_MS;
  const captureKittyEnvImpl = overrides.captureKittyEnv ?? captureKittyEnv;
  const queryKittyWindowFocusedImpl = overrides.queryKittyWindowFocused ?? queryKittyWindowFocused;
  const focusKittyWindowImpl = overrides.focusKittyWindow ?? focusKittyWindow;
  const readAllStateFilesImpl =
    overrides.readAllStateFiles ?? ((cleanupStale = true) => readAllStateFiles(cleanupStale, sessionsDir));
  const writeStateFileImpl = overrides.writeStateFile ?? ((state: SessionStateFile) => writeStateFile(state, sessionsDir));
  const removeStateFileImpl = overrides.removeStateFile ?? ((pid: number) => removeStateFile(pid, sessionsDir));
  const buildMenuEntriesImpl = overrides.buildMenuEntries ?? (() => buildMenuEntries(sessionsDir));
  const watchDirImpl = overrides.watchDir ?? watch;
  const registerProcessHandlers = overrides.registerProcessHandlers ?? true;

  // In-memory state
  let lastCtx: ExtensionContext | null = null;
  let kittyEnv = captureKittyEnvImpl();
  let currentState: SessionState = "idle";
  let waitingSince: string | null = null;
  let waitingAckOnFocus = false;
  let stateSeq = 0;
  let focusPollGeneration = 0;
  let watcher: FSWatcher | null = null;
  let debounceTimer: ReturnType<typeof setTimeout> | null = null;
  let sweepTimer: ReturnType<typeof setInterval> | null = null;
  let lastRenderedSignature: string | null = null;

  // Helpers

  function getSessionName(): string {
    // Use stored context to get the session name from the session manager.
    // Falls back to CWD basename, then PID if all else fails.
    if (lastCtx) {
      try {
        const name = lastCtx.sessionManager.getSessionName();
        if (name) return name;
      } catch { /* ignore */ }
    }
    // Secondary fallback: CWD basename (what the terminal tab shows)
    try {
      const cwd = process.cwd();
      const home = process.env.HOME || "";
      if (cwd === home) return "~";
      return basename(cwd);
    } catch { /* ignore */ }
    // Last resort
    return `omp-${process.pid}`;
  }

  /** Write the current state to ~/.omp/agent/session-bridge/<pid>.json. Only if Kitty. */
  function persist(): void {
    if (!kittyEnv) return;

    const file: SessionStateFile = {
      pid: process.pid,
      sessionName: getSessionName(),
      kittyWindowId: kittyEnv.windowId,
      kittySocketPath: kittyEnv.socketPath,
      kittyPid: kittyEnv.pid,
      state: currentState,
      cwd: process.cwd(),
      updatedAt: new Date().toISOString(),
    };

    if (currentState === "waiting" && waitingSince) {
      file.waitingSince = waitingSince;
    }

    try {
      writeStateFileImpl(file);
    } catch { /* non-fatal: next state change retries */ }
    refreshWidget();
  }

  /**
   * Transition to a new state, persist, and refresh the widget.
   *
   * Completion waits are acknowledged when Kitty regains focus. Interactive
   * waits such as ask dialogs must remain waiting while the focused user is
   * deciding.
   */
  function setState(
    state: SessionState,
    options: { acknowledgeOnFocus?: boolean } = {},
  ): void {
    stateSeq++;
    const enteringWaiting = state === "waiting" && currentState !== "waiting";
    let shouldArmFocusPoll = false;
    if (state === "waiting") {
      if (enteringWaiting || !waitingSince) {
        waitingSince = new Date().toISOString();
      }
      if (options.acknowledgeOnFocus === false) {
        waitingAckOnFocus = false;
        focusPollGeneration++;
      } else if (!waitingAckOnFocus) {
        waitingAckOnFocus = true;
        shouldArmFocusPoll = true;
      }
    } else {
      waitingSince = null;
      waitingAckOnFocus = false;
      focusPollGeneration++;
    }
    currentState = state;
    if (state === "working") armWorkingWatchdog();
    persist();
    if (shouldArmFocusPoll) {
      const generation = ++focusPollGeneration;
      armWaitingFocusPoll(generation);
    }
  }

  /** Poll only while one completion remains unacknowledged. */
  function armWaitingFocusPoll(generation: number): void {
    if (!kittyEnv) return;
    const { socketPath, windowId } = kittyEnv;
    let focusedConfirmations = 0;
    const scheduleNext = (delay: number): void => {
      if (lastCtx?.setTimeout) {
        lastCtx.setTimeout(() => { void check(); }, delay);
      } else {
        const timer = globalThis.setTimeout(() => { void check(); }, delay);
        unrefHandle(timer);
      }
    };
    const check = async (): Promise<void> => {
      if (generation !== focusPollGeneration || currentState !== "waiting") return;
      const focused = await queryKittyWindowFocusedImpl(
        (command, args, options) => pi.exec(command, args, options),
        socketPath,
        windowId,
      );
      if (generation !== focusPollGeneration || currentState !== "waiting") return;
      if (focused === true) {
        focusedConfirmations++;
        if (focusedConfirmations >= 2) {
          setState("idle");
          return;
        }
      } else {
        focusedConfirmations = 0;
      }
      const delay = focused === true ? focusConfirmMs : focusPollMs;
      scheduleNext(delay);
    };
    void check();
  }

  /** Resolve a completed turn: only mark "waiting" when the Kitty pane is confirmed unfocused. */
  async function handleCompletion(): Promise<void> {
    if (!kittyEnv) return;
    const seq = stateSeq;
    const focused = await queryKittyWindowFocusedImpl(
      (command, args, options) => pi.exec(command, args, options),
      kittyEnv.socketPath,
      kittyEnv.windowId,
    );
    if (seq !== stateSeq) return;
    setState(focused === false ? "waiting" : "idle");
  }

  /**
   * Self-healing fallback for hosts where agent_end never fires (e.g. RPC
   * harnesses): while "working", re-check every WORKING_WATCHDOG_MS and mark the
   * completion waiting once the context is quiet. The isIdle/pending gates keep
   * long turns (and queued follow-ups) correctly marked as working.
   */
  let _watchdogArmed = false;
  function armWorkingWatchdog(): void {
    if (_watchdogArmed || !lastCtx?.setTimeout) return;
    _watchdogArmed = true;
    const check = () => {
      _watchdogArmed = false;
      if (currentState !== "working") return;
      try {
        if (!lastCtx?.isIdle?.() || lastCtx?.hasPendingMessages?.()) {
          armWorkingWatchdog(); // still genuinely busy - keep watching
          return;
        }
        void handleCompletion();
      } catch { /* contained */ }
    };
    lastCtx.setTimeout(check, workingWatchdogMs);
  }

  function computeCounts(files: SessionStateFile[]): { waiting: number; working: number; total: number } | null {
    if (files.length === 0) return null;
    return {
      waiting: files.filter((f) => f.state === "waiting").length,
      working: files.filter((f) => f.state === "working").length,
      total: files.length,
    };
  }

  function formatSignature(counts: { waiting: number; working: number; total: number } | null): string {
    return counts ? `${counts.waiting}:${counts.working}:${counts.total}` : "none";
  }

  /**
   * Rebuild the below-editor widget: "<w> waiting . <working>/<open>", right-aligned.
   * The waiting segment renders in the theme's accent color; it is omitted at zero,
   * and the widget is removed when there is nothing to show.
   */
  function refreshWidget(prefetchedFiles?: SessionStateFile[]): void {
    if (!lastCtx?.ui?.setWidget) return;
    try {
      let counts: { waiting: number; working: number; total: number } | null = null;
      if (kittyEnv) {
        const files = prefetchedFiles ?? readAllStateFilesImpl(true);
        counts = computeCounts(files);
      }
      lastRenderedSignature = formatSignature(counts);

      // Component form so render(width) can right-pad and theme.fg can color
      // the waiting segment at render time (theme can change between refreshes).
      const content = counts
        ? (_tui, theme) => ({
            render: (width: number): readonly string[] => {
              const segments: string[] = [];
              let visible = 0;
              if (counts!.waiting > 0) {
                const text = `${counts!.waiting} waiting`;
                segments.push(theme.fg("accent", text));
                visible += text.length;
              }
              const stat = `${counts!.working}/${counts!.total}`;
              segments.push(stat);
              visible += stat.length + (segments.length > 1 ? 3 : 0);
              const pad = Math.max(0, width - visible);
              return [pad > 0 ? " ".repeat(pad) + segments.join(" \u00b7 ") : segments.join(" \u00b7 ")];
            },
          })
        : undefined;
      lastCtx.ui.setWidget(WIDGET_KEY, content, { placement: "belowEditor" });
    } catch { /* widget failures must never break the session */ }
  }

  /** Coalesce fs.watch bursts into one debounced widget refresh (~250ms). */
  function scheduleRefresh(): void {
    if (debounceTimer) return;
    debounceTimer = globalThis.setTimeout(() => {
      debounceTimer = null;
      try { refreshWidget(); } catch { /* contained */ }
    }, debounceMs);
    unrefHandle(debounceTimer);
  }

  function closeWatcherAndTimers(): void {
    if (watcher) {
      try { watcher.close(); } catch { /* ignore */ }
      watcher = null;
    }
    if (debounceTimer) {
      globalThis.clearTimeout(debounceTimer);
      debounceTimer = null;
    }
    if (sweepTimer) {
      globalThis.clearInterval(sweepTimer);
      sweepTimer = null;
    }
  }

  // Shared sheesh menu logic (used by /sheesh command and ctrl+space)

  async function runSheeshMenu(ctx: { ui: ExtensionContext["ui"] }): Promise<void> {
    if (!kittyEnv) {
      ctx.ui.notify(
        "session-bridge: not running inside Kitty. Kitty env vars missing.",
        "warning",
      );
      return;
    }

    // Flush current session state to disk before reading - ensures
    // the latest session name (from /rename) is reflected immediately.
    persist();

    const entries = buildMenuEntriesImpl().filter((e) => !e.isSelf);

    if (entries.length === 0) {
      ctx.ui.notify("No other omp sessions found.", "info");
      return;
    }
    const glyphs = STATE_ICON;
    function itemLabel(entry: (typeof entries)[number]): string {
      // Single-line label: the select component renders `description` on its own
      // line with a hardcoded 4-space indent (vs 2-char label gutter), which
      // never aligns. Folding keeps every field on one aligned line.
      return `${glyphs[entry.state]} ${entry.sessionName}${entry.elapsed ? ` (${entry.elapsed})` : ""}`
        + ` — ${entry.cwd}`;
    }
    interface SheeshItem {
      label: string;
      pid: number;
    }
    const items: SheeshItem[] = entries.map((entry) => ({
      label: itemLabel(entry),
      pid: entry.pid,
    }));

    // ctx.ui.select resolves to the selected item value, or undefined on cancel.
    const chosen = await ctx.ui.select("Jump to session", items);
    if (chosen === undefined) return;

    const selected = typeof chosen === "string"
      ? entries.find((e) => itemLabel(e) === chosen)
      : entries.find((e) => e.pid === chosen.pid);
    if (!selected) return;
    ctx.ui.notify(`Jumping to "${selected.sessionName}"...`, "info");

    // Wrap, don't detach: ExtensionAPI.exec reads `this.cwd`, so an unbound
    // reference would throw "undefined is not an object (evaluating 'this.cwd')".
    const result = await focusKittyWindowImpl(
      (command, args, options) => pi.exec(command, args, options),
      selected.kittySocketPath,
      selected.kittyWindowId,
    );

    if (!result.success) {
      ctx.ui.notify(
        `Failed to focus session "${selected.sessionName}": ${result.error}`,
        "error",
      );
    }
  }

  pi.registerCommand("sheesh", {
    description: "Switch between omp sessions (list and jump)",
    handler: async (_args, ctx) => {
      await runSheeshMenu(ctx);
    },
  });

  pi.registerCommand("waiting-refresh", {
    description: "Recount active waiting sessions and refresh the footer",
    handler: async (_args, ctx) => {
      if (kittyEnv) persist();

      const waiting = buildMenuEntriesImpl().filter((entry) => entry.state === "waiting");
      refreshWidget();

      if (waiting.length === 0) {
        ctx.ui.notify("0 active waiting sessions", "info");
        return;
      }

      const summary = waiting
        .map((entry) => entry.elapsed ? `${entry.sessionName} (${entry.elapsed})` : entry.sessionName)
        .join(", ");
      ctx.ui.notify(`${waiting.length} active waiting: ${summary}`, "info");
    },
  });

  // Deliberately no arrow-key shortcut: a global hook risks swallowing editor cursor movement.
  pi.registerShortcut("ctrl+space", {
    description: "Open session bridge menu",
    handler: async (ctx) => {
      await runSheeshMenu(ctx);
    },
  });

  // Hooks

  // session_start: initialize state and capture Kitty env
  pi.on("session_start", async (_event, ctx) => {
    lastCtx = ctx;
    closeWatcherAndTimers();
    kittyEnv = captureKittyEnvImpl();

    if (!kittyEnv) {
      // Not running in Kitty - extension is dormant
      refreshWidget();
      return;
    }

    // Ensure directory exists before watching so fs.watch always binds on fresh setups.
    try {
      mkdirSync(sessionsDir, { recursive: true });
      watcher = watchDirImpl(sessionsDir, scheduleRefresh);
      watcher.on?.("error", () => { /* keep periodic sweep alive */ });
      unrefHandle(watcher);
    } catch {
      // fs.watch may still fail on unusual filesystems; periodic sweep below handles updates.
    }

    sweepTimer = globalThis.setInterval(() => {
      if (!kittyEnv) return;
      try {
        const files = readAllStateFilesImpl(true);
        const nextSig = formatSignature(computeCounts(files));
        if (nextSig !== lastRenderedSignature) {
          refreshWidget(files);
        }
      } catch { /* contained */ }
    }, sweepIntervalMs);
    unrefHandle(sweepTimer);

    // Write initial idle state and refresh widget
    setState("idle");
  });

  // agent_start: every low-level run is active, including retries and queued follow-ups.
  pi.on("agent_start", async () => {
    if (!kittyEnv) return;
    setState("working");
  });

  // ask blocks inside the tool while the user chooses an answer. Keep this
  // distinct from a completed turn: focus is required to answer and therefore
  // must not acknowledge the waiting state.
  const handleToolLifecycle = (
    event: { type: "tool_call" | "tool_result"; toolName: string },
    ctx: ExtensionContext,
  ): void => {
    if (!kittyEnv) return;
    const state = stateForToolLifecycle(event);
    if (!state) return;
    lastCtx = ctx;
    setState(state, { acknowledgeOnFocus: false });
  };
  pi.on("tool_call", handleToolLifecycle);
  pi.on("tool_result", handleToolLifecycle);

  // OMP emits terminal agent_end only after maintenance and marks continuations explicitly.
  pi.on("agent_end", async (event, ctx) => {
    if (!kittyEnv || event.willContinue) return;
    lastCtx = ctx;
    await handleCompletion();
  });

  // input: submitted interactive input is a fallback completion acknowledgement.
  pi.on("input", async (event) => {
    if (!kittyEnv || event.source !== "interactive") return;
    if (currentState === "waiting") setState("idle");
  });

  // Cleanup on process exit

  function cleanup(): void {
    closeWatcherAndTimers();
    focusPollGeneration++;
    waitingAckOnFocus = false;
    if (kittyEnv) {
      removeStateFileImpl(process.pid);
    }
    refreshWidget();
  }

  pi.on("session_shutdown", async () => {
    cleanup();
  });

  if (registerProcessHandlers) {
    process.on("exit", cleanup);

    // Also try to clean up on SIGTERM/SIGINT
    ["SIGTERM", "SIGINT", "SIGHUP"].forEach((signal) => {
      process.on(signal, () => {
        cleanup();
        process.exit(0);
      });
    });
  }
}

export default function sessionBridgeExtension(pi: ExtensionAPI): void {
  // OMP rebinds extension factories into in-process subagent sessions. They
  // share this PID and would otherwise overwrite the root session's state when
  // their own agent loop ends.
  if (process.argv.includes("--no-session") || _rootSessionRegistered) return;
  _rootSessionRegistered = true;
  registerSessionBridge(pi);
}
