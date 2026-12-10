import { describe, expect, test } from "bun:test";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import sessionBridgeExtension, { stateForToolLifecycle } from "./index.js";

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
  } as unknown as ExtensionAPI;

  return { api, handlers, commands, shortcuts };
}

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
});

describe("stateForToolLifecycle", () => {
  test("waits for ask input and resumes when ask returns", () => {
    expect(stateForToolLifecycle({ type: "tool_call", toolName: "ask" })).toBe("waiting");
    expect(stateForToolLifecycle({ type: "tool_result", toolName: "ask" })).toBe("working");
    expect(stateForToolLifecycle({ type: "tool_call", toolName: "read" })).toBeNull();
    expect(stateForToolLifecycle({ type: "tool_result", toolName: "read" })).toBeNull();
  });
});
