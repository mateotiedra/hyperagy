import { describe, expect, test } from "bun:test";
import { queryKittyWindowFocused } from "./kitty.js";
import type { KittyExecutor } from "./kitty.js";

const focusedTree = JSON.stringify([
  {
    id: 1,
    is_focused: true,
    tabs: [
      {
        id: 2,
        is_focused: true,
        windows: [
          { id: 42, is_focused: true },
        ],
      },
    ],
  },
]);

const unfocusedTree = JSON.stringify([
  {
    id: 1,
    is_focused: true,
    tabs: [
      {
        id: 2,
        is_focused: true,
        windows: [
          { id: 42, is_focused: false },
        ],
      },
    ],
  },
]);

describe("queryKittyWindowFocused", () => {
  test("runs the bounded Kitty query and returns true for the focused target", async () => {
    let invocation: { command: string; args: string[]; timeout: number } | null = null;
    const executor: KittyExecutor = async (command, args, options) => {
      invocation = { command, args, timeout: options.timeout };
      return { stdout: focusedTree, stderr: "", code: 0 };
    };

    const focused = await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42);

    expect(focused).toBe(true);
    expect(invocation).toEqual({
      command: "kitty",
      args: ["@", "--to", "unix:/tmp/kitty-1", "ls", "--match", "id:42"],
      timeout: 5000,
    });
  });

  test("returns false for a matching unfocused target", async () => {
    const executor: KittyExecutor = async () => ({ stdout: unfocusedTree, stderr: "", code: 0 });

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42)).toBe(false);
  });

  test("returns false when the window is active inside an unfocused tab", async () => {
    const stdout = JSON.stringify([
      {
        is_focused: true,
        tabs: [{ is_focused: false, windows: [{ id: 42, is_focused: true }] }],
      },
    ]);
    const executor: KittyExecutor = async () => ({ stdout, stderr: "", code: 0 });

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42)).toBe(false);
  });

  test("ignores matching ids outside nested terminal windows", async () => {
    const stdout = JSON.stringify([
      {
        id: 42,
        is_focused: true,
        tabs: [{ id: 42, is_focused: true, windows: [{ id: 42, is_focused: false }] }],
      },
    ]);
    const executor: KittyExecutor = async () => ({ stdout, stderr: "", code: 0 });

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42)).toBe(false);
  });

  test("returns null when the target window is missing", async () => {
    const executor: KittyExecutor = async () => ({ stdout: focusedTree, stderr: "", code: 0 });

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 99)).toBeNull();
  });

  test("returns null when the target focus field is not boolean", async () => {
    const stdout = JSON.stringify([{ tabs: [{ windows: [{ id: 42, is_focused: "yes" }] }] }]);
    const executor: KittyExecutor = async () => ({ stdout, stderr: "", code: 0 });

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42)).toBeNull();
  });

  test("returns null for malformed JSON", async () => {
    const executor: KittyExecutor = async () => ({ stdout: "not-json", stderr: "", code: 0 });

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42)).toBeNull();
  });

  test("returns null for a non-zero exit", async () => {
    const executor: KittyExecutor = async () => ({ stdout: focusedTree, stderr: "denied", code: 1 });

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42)).toBeNull();
  });

  test("returns null for a killed command", async () => {
    const executor: KittyExecutor = async () => ({ stdout: focusedTree, stderr: "", code: 0, killed: true });

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42)).toBeNull();
  });

  test("returns null when the executor rejects", async () => {
    const executor: KittyExecutor = async () => {
      throw new Error("remote control unavailable");
    };

    expect(await queryKittyWindowFocused(executor, "unix:/tmp/kitty-1", 42)).toBeNull();
  });
});
