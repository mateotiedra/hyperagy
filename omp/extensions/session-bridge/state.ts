/**
 * File-based state persistence for session-bridge.
 *
 * Layout:
 *   ~/.omp/agent/session-bridge/
 *   ├── 5347.json   <- this session
 *   ├── 5539.json   <- another omp session
 *   └── 15455.json  <- another omp session
 *
 * Stale files (dead PIDs) are cleaned up on read.
 */

import { existsSync, readFileSync, writeFileSync, readdirSync, mkdirSync, unlinkSync, renameSync } from "node:fs";
import { readFileSync as readFileRaw } from "node:fs";
import { join, extname, basename } from "node:path";
import { homedir } from "node:os";
import type { SessionStateFile } from "./types.js";

const SESSIONS_DIR = join(homedir(), ".omp", "agent", "session-bridge");

/** Per-process random session token, generated once on first write. */
let _sessionId: string | null = null;

/** Per-process start time, captured once on first write. */
let _processStartTime: number | null = null;

function getSessionId(): string {
  if (!_sessionId) {
    _sessionId = Math.random().toString(16).slice(2, 10);
  }
  return _sessionId;
}

/**
 * This process instance's session token. Comparing tokens (not just PIDs)
 * makes self-detection robust even if a host sandbox reports a foreign pid.
 */
export function getOwnSessionId(): string {
  return getSessionId();
}

function getOwnStartTime(): number | null {
  if (_processStartTime === null) {
    _processStartTime = getProcessStartTime(process.pid);
  }
  return _processStartTime;
}

/** Get the file path for a given PID. */
export function getStateFilePath(pid: number, sessionsDir: string = SESSIONS_DIR): string {
  return join(sessionsDir, `${pid}.json`);
}

function unlinkBestEffort(path: string): void {
  try {
    unlinkSync(path);
  } catch {
    // Ignore deletion failures - file may already be gone
  }
}

function removeSessionFiles(pid: number, sessionsDir: string): void {
  unlinkBestEffort(getStateFilePath(pid, sessionsDir));
  unlinkBestEffort(join(sessionsDir, `.${pid}.lock`));
}

/** Write the current session state to ~/.omp/agent/session-bridge/<pid>.json (atomic: .tmp then rename). */
export function writeStateFile(state: SessionStateFile, sessionsDir: string = SESSIONS_DIR): void {
  mkdirSync(sessionsDir, { recursive: true });

  // Attach per-process identity fields (generated once) for PID-reuse detection
  state.sessionId = getSessionId();
  state.startTime = getOwnStartTime() ?? undefined;

  const path = getStateFilePath(state.pid, sessionsDir);
  const nonce = Math.random().toString(16).slice(2, 6);
  const tmp = `${path}.${process.pid}.${Date.now()}.${nonce}.tmp`;
  try {
    writeFileSync(tmp, JSON.stringify(state, null, 2), "utf-8");
    renameSync(tmp, path);
  } catch (err) {
    unlinkBestEffort(tmp);
    throw err;
  }
}

/** Remove the state file for a given PID. */
export function removeStateFile(pid: number, sessionsDir: string = SESSIONS_DIR): void {
  removeSessionFiles(pid, sessionsDir);
}

/**
 * Read the process state and start time from /proc/<pid>/stat.
 * Returns null if /proc is unavailable.
 */
export function getProcessStat(pid: number): { state: string; startTime: number } | null {
  try {
    const stat = readFileRaw(`/proc/${pid}/stat`, "utf-8");
    // The comm field (field 2) is in parentheses and may contain spaces.
    // Find the closing paren, then split the remaining fields.
    const closeParen = stat.lastIndexOf(")");
    if (closeParen < 0) return null;
    const fields = stat.substring(closeParen + 2).split(" ");
    // state is field 3 (fields[0]); starttime is field 22 (fields[19]).
    const state = fields[0];
    const startTime = parseInt(fields[19], 10);
    if (!state || isNaN(startTime)) return null;
    return { state, startTime };
  } catch {
    return null; // /proc unavailable or permission denied
  }
}

/**
 * Read the process start time from /proc/<pid>/stat (field 22, in clock ticks since boot).
 * Returns the starttime value or null if /proc is unavailable.
 * This is used for PID-reuse detection: if the start time in the state file
 * doesn't match the actual process at that PID, the file is stale.
 */
export function getProcessStartTime(pid: number): number | null {
  return getProcessStat(pid)?.startTime ?? null;
}

/** Check if a process with the given PID is still alive (rejecting PID <= 1 and Z/X zombies). */
export function isPidAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 1) return false;
  try {
    // Sending signal 0 does not actually send a signal - it just checks
    // if the process exists and we have permission to signal it.
    process.kill(pid, 0);
  } catch (err) {
    if ((err as NodeJS.ErrnoException)?.code !== "EPERM") {
      return false;
    }
  }
  const procStat = getProcessStat(pid);
  if (procStat && (procStat.state === "Z" || procStat.state === "X")) {
    return false;
  }
  return true;
}

/**
 * Read all session state files from ~/.omp/agent/session-bridge/.
 * Skips files whose PID is no longer alive, and optionally deletes them.
 * Returns parsed SessionStateFile objects, sorted by state priority.
 */
export function readAllStateFiles(
  cleanupStale: boolean = true,
  sessionsDir: string = SESSIONS_DIR,
): SessionStateFile[] {
  if (!existsSync(sessionsDir)) return [];

  const files = readdirSync(sessionsDir).filter((f) => extname(f) === ".json");
  const results: SessionStateFile[] = [];

  for (const file of files) {
    const pid = parseInt(basename(file, ".json"), 10);
    if (!Number.isInteger(pid) || `${pid}` !== basename(file, ".json")) continue;

    const path = join(sessionsDir, file);
    if (pid <= 1) {
      if (cleanupStale) removeSessionFiles(pid, sessionsDir);
      continue;
    }

    // Read and parse first - need the data before we can validate identity
    let parsed: SessionStateFile | null = null;
    try {
      const raw = readFileSync(path, "utf-8");
      const candidate = JSON.parse(raw) as Partial<SessionStateFile> | null;
      if (
        candidate !== null &&
        typeof candidate === "object" &&
        typeof candidate.pid === "number" &&
        candidate.pid > 1 &&
        candidate.pid === pid &&
        typeof candidate.state === "string"
      ) {
        parsed = candidate as SessionStateFile;
      }
    } catch (err) {
      if ((err as NodeJS.ErrnoException)?.code === "ENOENT") {
        continue;
      }
      // Corrupt file - delete and skip
      if (cleanupStale) removeSessionFiles(pid, sessionsDir);
      continue;
    }

    if (!parsed) {
      if (cleanupStale) removeSessionFiles(pid, sessionsDir);
      continue;
    }

    // Stale detection:
    // Phase 1: PID aliveness check (including zombie/dead /proc state)
    if (!isPidAlive(pid)) {
      if (cleanupStale) removeSessionFiles(pid, sessionsDir);
      continue;
    }

    // Phase 2: PID-reuse detection via /proc start time comparison.
    // If the stored startTime doesn't match the actual process at this PID,
    // the PID was reused and this state file belongs to a dead session.
    if (parsed.startTime != null) {
      const procStat = getProcessStat(pid);
      if (procStat !== null && procStat.startTime !== parsed.startTime) {
        // PID was reused - stale file
        if (cleanupStale) removeSessionFiles(pid, sessionsDir);
        continue;
      }
    }
    // If parsed.startTime is null (old-format file on non-Linux),
    // we fall through and accept it (backward-compatible).

    results.push(parsed);
  }

  return results;
}

/**
 * Format a waitingSince ISO timestamp as a human-readable elapsed string.
 * Returns "" for non-waiting sessions or missing timestamps.
 */
export function formatElapsedTime(waitingSince?: string): string {
  if (!waitingSince) return "";

  try {
    const waiting = new Date(waitingSince).getTime();
    if (isNaN(waiting)) return "";

    const now = Date.now();
    const diffMs = now - waiting;

    if (diffMs < 0) return "just now";

    const seconds = Math.floor(diffMs / 1000);
    if (seconds < 60) return `${seconds}s ago`;

    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m ago`;

    const hours = Math.floor(minutes / 60);
    return `${hours}h ${minutes % 60}m ago`;
  } catch {
    return "";
  }
}
