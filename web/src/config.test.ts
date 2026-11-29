import { afterEach, describe, expect, it, vi } from "vitest";

async function loadConfig(env: Record<string, string>) {
  vi.resetModules();
  for (const [name, value] of Object.entries(env)) vi.stubEnv(name, value);
  return import("./config");
}

afterEach(() => vi.unstubAllEnvs());

describe("Canvas sign-in URL", () => {
  it.each([
    ["wss://socket.example.test/", "https://socket.example.test/oauth/start"],
    ["wss://socket.example.test:8443/ws", "https://socket.example.test:8443/oauth/start"],
    ["ws://127.0.0.1:8775/", "http://127.0.0.1:8775/oauth/start"],
    ["WSS://socket.example.test/", "https://socket.example.test/oauth/start"],
  ])("is the socket host's /oauth/start for %s", async (endpoint, expected) => {
    const config = await loadConfig({ VITE_WS_ENDPOINT: endpoint, VITE_CANVAS_ACCOUNT_MODE: "personal" });
    expect(config.PERSONAL_ACCOUNT_MODE).toBe(true);
    expect(config.CANVAS_SIGN_IN_URL).toBe(expected);
  });

  it.each(["", "shared", "demo", "Personal", "personal "])("is off unless the mode is exactly personal (%j)", async (mode) => {
    const config = await loadConfig({ VITE_WS_ENDPOINT: "wss://socket.example.test/", VITE_CANVAS_ACCOUNT_MODE: mode });
    expect(config.PERSONAL_ACCOUNT_MODE).toBe(false);
    expect(config.CANVAS_SIGN_IN_URL).toBe("");
  });
});
