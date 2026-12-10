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
import { watch } from "node:fs";
import type { FSWatcher } from "node:fs";
import { homedir } from "node:os";
import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import type { SessionState, SessionStateFile } from "./types.js";
import { writeStateFile, removeStateFile, readAllStateFiles } from "./state.js";
import { buildMenuEntries } from "./menu.js";
import { captureKittyEnv, focusKittyWindow, queryKittyWindowFocused } from "./kitty.js";

const WIDGET_KEY = "session-bridge";
const SESSIONS_DIR = join(homedir(), ".omp", "agent", "session-bridge");
const FOCUS_POLL_MS = 1_000;
const FOCUS_CONFIRM_MS = 100;

/** Emoji per session state. */
const STATE_ICON: Record<SessionState, string> = {
  waiting: "🔔",
  working: "🚀",
  idle: "💤",
};

/** Debounced widget re-render trigger - coalesces rapid fs.watch events. */
let _debounceTimer: (() => void) | null = null;

/** Only the process's root session may publish its PID-scoped bridge state. */
let _rootSessionRegistered = false;

export function stateForToolLifecycle(event: {
  type: "tool_call" | "tool_result";
  toolName: string;
}): SessionState | null {
  if (event.toolName !== "ask") return null;
  return event.type === "tool_call" ? "waiting" : "working";
}

export default function sessionBridgeExtension(pi: ExtensionAPI): void {
  // OMP rebinds extension factories into in-process subagent sessions. They
  // share this PID and would otherwise overwrite the root session's state when
  // their own agent loop ends.
  if (process.argv.includes("--no-session") || _rootSessionRegistered) return;
  _rootSessionRegistered = true;

  // In-memory state
  let lastCtx: ExtensionContext | null = null;
  let kittyEnv = captureKittyEnv();
  let currentState: SessionState = "idle";
  let waitingSince: string | null = null;
  let focusPollGeneration = 0;
  let watcher: FSWatcher | null = null;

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
      writeStateFile(file);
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
    const enteringWaiting = state === "waiting" && currentState !== "waiting";
    if (state === "waiting") {
      if (enteringWaiting) waitingSince = new Date().toISOString();
      if (options.acknowledgeOnFocus === false) focusPollGeneration++;
    } else {
      waitingSince = null;
      focusPollGeneration++;
    }
    currentState = state;
    if (state === "working") armWorkingWatchdog();
    persist();
    if (enteringWaiting && options.acknowledgeOnFocus !== false) {
      const generation = ++focusPollGeneration;
      armWaitingFocusPoll(generation);
    }
  }

  /** Poll only while one completion remains unacknowledged. */
  function armWaitingFocusPoll(generation: number): void {
    if (!kittyEnv) return;
    const { socketPath, windowId } = kittyEnv;
    let focusedConfirmations = 0;
    const check = async (): Promise<void> => {
      if (generation !== focusPollGeneration || currentState !== "waiting") return;
      const focused = await queryKittyWindowFocused(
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
      const delay = focused === true ? FOCUS_CONFIRM_MS : FOCUS_POLL_MS;
      lastCtx?.setTimeout(() => { void check(); }, delay);
    };
    void check();
  }

  /**
   * Self-healing fallback for hosts where agent_end never fires (e.g. RPC
   * harnesses): while "working", re-check every WORKING_WATCHDOG_MS and mark the
   * completion waiting once the context is quiet. The isIdle/pending gates keep
   * long turns (and queued follow-ups) correctly marked as working.
   */
  const WORKING_WATCHDOG_MS = 30_000;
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
        setState("waiting");
      } catch { /* contained */ }
    };
    lastCtx.setTimeout(check, WORKING_WATCHDOG_MS);
  }


  /**
   * Rebuild the below-editor widget: "<w> waiting . <working>/<open>", right-aligned.
   * The waiting segment renders in the theme's accent color; it is omitted at zero,
   * and the widget is removed when there is nothing to show.
   */
  function refreshWidget(): void {
    if (!lastCtx?.ui?.setWidget) return;
    try {
      let counts: { waiting: number; working: number; total: number } | null = null;
      if (kittyEnv) {
        const files = readAllStateFiles(true);
        if (files.length > 0) {
          counts = {
            waiting: files.filter((f) => f.state === "waiting").length,
            working: files.filter((f) => f.state === "working").length,
            total: files.length,
          };
        }
      }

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
    if (_debounceTimer) return;
    _debounceTimer = () => {
      _debounceTimer = null;
      try { refreshWidget(); } catch { /* contained */ }
    };
    lastCtx?.setTimeout(_debounceTimer, 250);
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

    const entries = buildMenuEntries().filter((e) => !e.isSelf);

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
    const result = await focusKittyWindow(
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

      const waiting = buildMenuEntries().filter((entry) => entry.state === "waiting");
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
    kittyEnv = captureKittyEnv();

    if (!kittyEnv) {
      // Not running in Kitty - extension is dormant
      return;
    }

    // Watch the sessions directory so this session's widget re-renders
    // when OTHER omp sessions write their state files.
    try {
      watcher = watch(SESSIONS_DIR, scheduleRefresh);
    } catch {
      // fs.watch may fail before the directory exists - non-critical,
      // the widget still re-renders on local interactions.
    }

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
    setState("waiting");
  });

  // input: submitted interactive input is a fallback completion acknowledgement.
  pi.on("input", async (event) => {
    if (!kittyEnv || event.source !== "interactive") return;
    if (currentState === "waiting") setState("idle");
  });

  // Cleanup on process exit

  function cleanup(): void {
    // Close the sessions directory watcher
    if (watcher) {
      try { watcher.close(); } catch { /* ignore */ }
      watcher = null;
    }
    // Clear debounce timer
    _debounceTimer = null;
    if (kittyEnv) {
      removeStateFile(process.pid);
    }
    refreshWidget();
  }

  pi.on("session_shutdown", async () => {
    cleanup();
  });

  process.on("exit", cleanup);

  // Also try to clean up on SIGTERM/SIGINT
  ["SIGTERM", "SIGINT", "SIGHUP"].forEach((signal) => {
    process.on(signal, () => {
      cleanup();
      process.exit(0);
    });
  });
}
