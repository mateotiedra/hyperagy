/**
 * Menu entry construction for the /sheesh session list.
 */

import { basename } from "node:path";
import type { MenuEntry, SessionStateFile } from "./types.js";
import { formatElapsedTime, readAllStateFiles, getOwnSessionId } from "./state.js";

export function buildMenuEntries(sessionsDir?: string): MenuEntry[] {
  const allSessions = readAllStateFiles(true, sessionsDir);
  const ownPid = process.pid;
  const ownSessionId = getOwnSessionId();

  const entries: MenuEntry[] = allSessions.map((s) => {
    // Fallback chain: stored name -> CWD basename -> PID
    let name = s.sessionName;
    if (!name || name.startsWith("omp-")) {
      try {
        const cwd = s.cwd || "";
        const home = process.env.HOME || "";
        name = cwd === home ? "~" : basename(cwd);
      } catch { name = `omp-${s.pid}`; }
    }
    return {
      state: s.state,
      sessionName: name,
      elapsed: s.state === "waiting" ? formatElapsedTime(s.waitingSince) : "",
      cwd: s.cwd,
      kittyWindowId: s.kittyWindowId,
      kittySocketPath: s.kittySocketPath,
      pid: s.pid,
      // PID match first; session token as fallback if a sandbox reports a foreign pid.
      isSelf: s.pid === ownPid || (s.sessionId !== undefined && s.sessionId === ownSessionId),
    };
  });

  // Sort: self last, then attention states, working, and idle.
  const stateOrder = { waiting: 0, working: 1, idle: 2 };

  entries.sort((a, b) => {
    // Self always last
    if (a.isSelf && !b.isSelf) return 1;
    if (!a.isSelf && b.isSelf) return -1;
    // Then by state priority
    const orderDiff = stateOrder[a.state] - stateOrder[b.state];
    if (orderDiff !== 0) return orderDiff;
    // Then alphabetically by name
    return a.sessionName.localeCompare(b.sessionName);
  });

  return entries;
}
