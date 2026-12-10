import { describe, expect, test } from "bun:test";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { SessionStateFile } from "./types.js";
import { getProcessStat, isPidAlive, readAllStateFiles, writeStateFile } from "./state.js";

function withTempDir(fn: (dir: string) => void): void {
  const dir = mkdtempSync(join(tmpdir(), "session-bridge-state-"));
  try {
    fn(dir);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

describe("session-bridge state persistence", () => {
  test("readAllStateFiles unlinks invalid schema JSON without throwing and preserves valid siblings", () => {
    withTempDir((dir) => {
      const livePid = process.pid;
      const valid: SessionStateFile = {
        pid: livePid,
        sessionName: "live-session",
        kittyWindowId: 1,
        kittySocketPath: "unix:/tmp/kitty-1",
        kittyPid: 1234,
        state: "working",
        cwd: dir,
        updatedAt: new Date().toISOString(),
      };
      writeStateFile(valid, dir);

      // Invalid schema files (missing pid/state, wrong pid type, pid <= 1, corrupt JSON)
      writeFileSync(join(dir, "200001.json"), "{}", "utf-8");
      writeFileSync(join(dir, ".200001.lock"), "", "utf-8");
      writeFileSync(join(dir, "200002.json"), JSON.stringify({ pid: "bad", state: "waiting" }), "utf-8");
      writeFileSync(join(dir, "1.json"), JSON.stringify({ pid: 1, state: "waiting" }), "utf-8");
      writeFileSync(join(dir, "200003.json"), "{corrupt", "utf-8");

      const entries = readAllStateFiles(true, dir);
      expect(entries.length).toBe(1);
      expect(entries[0]?.pid).toBe(livePid);
      expect(entries[0]?.state).toBe("working");

      expect(existsSync(join(dir, "200001.json"))).toBe(false);
      expect(existsSync(join(dir, ".200001.lock"))).toBe(false);
      expect(existsSync(join(dir, "200002.json"))).toBe(false);
      expect(existsSync(join(dir, "1.json"))).toBe(false);
      expect(existsSync(join(dir, "200003.json"))).toBe(false);
      expect(existsSync(join(dir, `${livePid}.json`))).toBe(true);
    });
  });

  test("readAllStateFiles unlinks dead PIDs and writeStateFile leaves no temp files", () => {
    withTempDir((dir) => {
      const deadPid = 999999;
      writeFileSync(
        join(dir, `${deadPid}.json`),
        JSON.stringify({
          pid: deadPid,
          sessionName: "dead",
          kittyWindowId: 2,
          kittySocketPath: "unix:/tmp/kitty-1",
          kittyPid: 1234,
          state: "waiting",
          cwd: dir,
          updatedAt: new Date().toISOString(),
        }),
        "utf-8",
      );

      const entries = readAllStateFiles(true, dir);
      expect(entries).toEqual([]);
      expect(existsSync(join(dir, `${deadPid}.json`))).toBe(false);

      const livePid = process.pid;
      writeStateFile(
        {
          pid: livePid,
          sessionName: "atomic-test",
          kittyWindowId: 3,
          kittySocketPath: "unix:/tmp/kitty-1",
          kittyPid: 1234,
          state: "idle",
          cwd: dir,
          updatedAt: new Date().toISOString(),
        },
        dir,
      );
      const written = JSON.parse(readFileSync(join(dir, `${livePid}.json`), "utf-8")) as SessionStateFile;
      expect(written.sessionName).toBe("atomic-test");
      expect(isPidAlive(1)).toBe(false);
      expect(isPidAlive(livePid)).toBe(true);
      expect(getProcessStat(livePid)?.startTime).toBeGreaterThan(0);
    });
  });
});
