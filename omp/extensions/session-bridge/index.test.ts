import { describe, expect, test } from "bun:test";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import type { FSWatcher } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import sessionBridgeExtension, { registerSessionBridge, stateForToolLifecycle } from "./index.js";
import type { SessionStateFile } from "./types.js";

type Handler = (...args: unknown[]) => unknown;

function createFakeApi(): {
  api: ExtensionAPI;
  handlers: Map<string, Handler[]>;
  commands: string[];
  shortcuts: string[];
} {
  const handlers = new Map<string, Handler[]>();
  const commands: string[] = [];
  const shortcuts: string[] = [];
  const api = {
    on(event: string, handler: Handler) {
      const registered = handlers.get(event) ?? [];
      registered.push(handler);
      handlers.set(event, registered);
    },
    registerCommand(name: string) {
      commands.push(name);
    },
    registerShortcut(shortcut: string) {
      shortcuts.push(shortcut);
    },
    async exec() {
      return { stdout: "", stderr: "", code: 0 };
    },
  } as unknown as ExtensionAPI;

  return { api, handlers, commands, shortcuts };
}

function createFakeCtx(): {
  ctx: ExtensionContext;
  renderedWidgets: Array<string[] | undefined>;
} {
  const renderedWidgets: Array<string[] | undefined> = [];
  const theme = { fg: (_role: string, text: string) => text };
  const ctx = {
    sessionManager: {
      getSessionName: () => "test-omp",
    },
    setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms),
    isIdle: () => true,
    hasPendingMessages: () => false,
    ui: {
      setWidget(_key: string, factory: ((tui: unknown, t: typeof theme) => { render: (w: number) => readonly string[] }) | undefined) {
        if (!factory) {
          renderedWidgets.push(undefined);
        } else {
          renderedWidgets.push([...factory(null, theme).render(80)]);
        }
      },
      notify() {},
    },
  } as unknown as ExtensionContext;

  return { ctx, renderedWidgets };
}

function withTempDir(fn: (dir: string) => Promise<void>): Promise<void> {
  const dir = mkdtempSync(join(tmpdir(), "session-bridge-idx-"));
  return fn(dir).finally(() => {
    rmSync(dir, { recursive: true, force: true });
  });
}

const wait = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms));

describe("sessionBridgeExtension", () => {
  test("registers bridge state hooks only for the root in-process session", () => {
    const root = createFakeApi();
    const subagent = createFakeApi();

    sessionBridgeExtension(root.api);
    sessionBridgeExtension(subagent.api);

    expect(root.handlers.has("session_start")).toBe(true);
    expect(root.handlers.has("agent_end")).toBe(true);
    expect(root.handlers.has("tool_call")).toBe(true);
    expect(root.handlers.has("tool_result")).toBe(true);
    expect(root.commands).toEqual(["sheesh", "waiting-refresh"]);
    expect(root.shortcuts).toEqual(["ctrl+space"]);

    expect(subagent.handlers.size).toBe(0);
    expect(subagent.commands).toEqual([]);
    expect(subagent.shortcuts).toEqual([]);
  });

  test("tool_call(ask) -> agent_end while unfocused arms focus polling and clears on focus", async () => {
    await withTempDir(async (dir) => {
      const { api, handlers } = createFakeApi();
      const { ctx } = createFakeCtx();
      let focused: boolean | null = false;

      registerSessionBridge(api, {
        sessionsDir: dir,
        sweepIntervalMs: 60_000,
        focusPollMs: 15,
        focusConfirmMs: 10,
        captureKittyEnv: () => ({ windowId: 4, socketPath: "unix:/tmp/kitty-1", pid: 100 }),
        queryKittyWindowFocused: async () => focused,
        registerProcessHandlers: false,
      });

      const onStart = handlers.get("session_start")![0]!;
      const onToolCall = handlers.get("tool_call")![0]!;
      const onAgentEnd = handlers.get("agent_end")![0]!;
      const onShutdown = handlers.get("session_shutdown")![0]!;

      await onStart({}, ctx);
      onToolCall({ type: "tool_call", toolName: "ask" }, ctx);

      const stateFile = join(dir, `${process.pid}.json`);
      expect((JSON.parse(readFileSync(stateFile, "utf-8")) as SessionStateFile).state).toBe("waiting");

      await onAgentEnd({ willContinue: false }, ctx);
      expect((JSON.parse(readFileSync(stateFile, "utf-8")) as SessionStateFile).state).toBe("waiting");

      focused = true;
      await wait(60);
      expect((JSON.parse(readFileSync(stateFile, "utf-8")) as SessionStateFile).state).toBe("idle");

      await onShutdown();
    });
  });

  test("agent_end while already focused writes idle directly without flashing waiting", async () => {
    await withTempDir(async (dir) => {
      const { api, handlers } = createFakeApi();
      const { ctx } = createFakeCtx();
      const writtenStates: string[] = [];

      registerSessionBridge(api, {
        sessionsDir: dir,
        sweepIntervalMs: 60_000,
        captureKittyEnv: () => ({ windowId: 4, socketPath: "unix:/tmp/kitty-1", pid: 100 }),
        queryKittyWindowFocused: async () => true,
        writeStateFile: (s) => {
          writtenStates.push(s.state);
        },
        readAllStateFiles: () => [],
        removeStateFile: () => {},
        registerProcessHandlers: false,
      });

      const onStart = handlers.get("session_start")![0]!;
      const onAgentStart = handlers.get("agent_start")![0]!;
      const onAgentEnd = handlers.get("agent_end")![0]!;
      const onShutdown = handlers.get("session_shutdown")![0]!;

      await onStart({}, ctx);
      await onAgentStart();
      await onAgentEnd({ willContinue: false }, ctx);

      expect(writtenStates).toEqual(["idle", "working", "idle"]);
      await onShutdown();
    });
  });

  test("session_start creates missing sessionsDir before watching and re-entry refreshes cleanly", async () => {
    await withTempDir(async (base) => {
      const sessionsDir = join(base, "nested", "session-bridge");
      const { api, handlers } = createFakeApi();
      const { ctx, renderedWidgets } = createFakeCtx();
      let closedCount = 0;
      let watchCallbacks: Array<() => void> = [];
      let siblingAlive = true;

      registerSessionBridge(api, {
        sessionsDir,
        debounceMs: 10,
        sweepIntervalMs: 25,
        captureKittyEnv: () => ({ windowId: 4, socketPath: "unix:/tmp/kitty-1", pid: 100 }),
        queryKittyWindowFocused: async () => true,
        watchDir: ((_path: string, cb: () => void) => {
          expect(existsSync(sessionsDir)).toBe(true);
          watchCallbacks.push(cb);
          return {
            close() {
              closedCount++;
            },
            on() {},
            unref() {},
          } as unknown as FSWatcher;
        }) as unknown as typeof import("node:fs").watch,
        readAllStateFiles: () => {
          const own: SessionStateFile = {
            pid: process.pid,
            sessionName: "self",
            kittyWindowId: 4,
            kittySocketPath: "unix:/tmp/kitty-1",
            kittyPid: 100,
            state: "idle",
            cwd: base,
            updatedAt: new Date().toISOString(),
          };
          if (!siblingAlive) return [own];
          return [
            own,
            {
              pid: 8888,
              sessionName: "other-agy",
              kittyWindowId: 5,
              kittySocketPath: "unix:/tmp/kitty-1",
              kittyPid: 100,
              state: "waiting",
              cwd: base,
              updatedAt: new Date().toISOString(),
            },
          ];
        },
        registerProcessHandlers: false,
      });

      const onStart = handlers.get("session_start")![0]!;
      const onShutdown = handlers.get("session_shutdown")![0]!;

      await onStart({}, ctx);
      expect(watchCallbacks.length).toBe(1);
      expect(renderedWidgets.at(-1)?.[0]).toContain("1 waiting");

      // Trigger a debounced fs.watch refresh, then re-enter session_start (simulating /new)
      watchCallbacks[0]!();
      await onStart({}, ctx);
      expect(closedCount).toBe(1);
      expect(watchCallbacks.length).toBe(2);

      // New watcher callback must still work (not wedged by prior debounce timer)
      siblingAlive = false;
      watchCallbacks[1]!();
      await wait(30);
      expect(renderedWidgets.at(-1)?.[0]).not.toContain("waiting");
      expect(renderedWidgets.at(-1)?.[0]).toContain("0/1");

      // Periodic sweep also catches changes with zero fs.watch events
      siblingAlive = true;
      await wait(50);
      expect(renderedWidgets.at(-1)?.[0]).toContain("1 waiting");

      await onShutdown();
    });
  });

  test("periodic sweep clears stale waiting count without fs.watch events", async () => {
    await withTempDir(async (dir) => {
      const { api, handlers } = createFakeApi();
      const { ctx, renderedWidgets } = createFakeCtx();
      let waitingCount = 1;

      registerSessionBridge(api, {
        sessionsDir: dir,
        sweepIntervalMs: 20,
        captureKittyEnv: () => ({ windowId: 4, socketPath: "unix:/tmp/kitty-1", pid: 100 }),
        queryKittyWindowFocused: async () => true,
        readAllStateFiles: () => {
          const own: SessionStateFile = {
            pid: process.pid,
            sessionName: "self",
            kittyWindowId: 4,
            kittySocketPath: "unix:/tmp/kitty-1",
            kittyPid: 100,
            state: "idle",
            cwd: dir,
            updatedAt: new Date().toISOString(),
          };
          if (waitingCount === 0) return [own];
          return [
            own,
            {
              pid: 9999,
              sessionName: "dead-agy",
              kittyWindowId: 9,
              kittySocketPath: "unix:/tmp/kitty-1",
              kittyPid: 100,
              state: "waiting",
              cwd: dir,
              updatedAt: new Date().toISOString(),
            },
          ];
        },
        registerProcessHandlers: false,
      });

      const onStart = handlers.get("session_start")![0]!;
      const onShutdown = handlers.get("session_shutdown")![0]!;

      await onStart({}, ctx);
      expect(renderedWidgets.at(-1)?.[0]).toContain("1 waiting");

      waitingCount = 0;
      await wait(50);
      expect(renderedWidgets.at(-1)?.[0]).not.toContain("waiting");
      expect(renderedWidgets.at(-1)?.[0]).toContain("0/1");

      await onShutdown();
    });
  });
});

describe("stateForToolLifecycle", () => {
  test("waits for ask input and resumes when ask returns", () => {
    expect(stateForToolLifecycle({ type: "tool_call", toolName: "ask" })).toBe("waiting");
    expect(stateForToolLifecycle({ type: "tool_result", toolName: "ask" })).toBe("working");
    expect(stateForToolLifecycle({ type: "tool_call", toolName: "read" })).toBeNull();
    expect(stateForToolLifecycle({ type: "tool_result", toolName: "read" })).toBeNull();
  });
});
