/**
 * Type definitions for session-bridge extension.
 *
 * Session states:
 *   "idle"    - omp is ready for input and the latest completion was viewed
 *   "working" - agent is actively processing a turn
 *   "waiting" - agent finished and its completion has not been viewed
 */

/** Current lifecycle state of the omp session. */
export type SessionState = "idle" | "working" | "waiting";

/** Information persisted to ~/.omp/agent/session-bridge/<pid>.json for inter-session discovery. */
export interface SessionStateFile {
  pid: number;
  sessionName: string;
  kittyWindowId: number;
  kittySocketPath: string; // e.g. "unix:/tmp/kitty-5347"
  kittyPid: number;
  state: SessionState;
  waitingSince?: string; // ISO 8601 timestamp set on the transition to "waiting"
  cwd: string;
  updatedAt: string; // ISO 8601 - last write time
  sessionId?: string; // random hex token generated once per process lifetime - used for PID-reuse detection
  startTime?: number; // process start time from /proc/self/stat (clock ticks since boot) - for PID-reuse detection
}

/** Entry displayed in the /sheesh menu. */
export interface MenuEntry {
  state: SessionState;
  sessionName: string;
  elapsed: string; // formatted "Xm ago" / "Xs ago" / "" for non-waiting
  cwd: string;
  kittyWindowId: number;
  kittySocketPath: string;
  pid: number;
  isSelf: boolean; // true if this is the current omp session
}
