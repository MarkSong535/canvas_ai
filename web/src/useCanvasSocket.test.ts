import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FakeWebSocket } from "./test/fakeWebSocket";
import { useCanvasSocket } from "./useCanvasSocket";

beforeEach(() => {
  FakeWebSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeWebSocket);
});

function connected(ticket?: string) {
  const hook = renderHook(() => useCanvasSocket("wss://socket.example.test/"));
  act(() => hook.result.current.connect("turnstile-token", ticket));
  const ws = FakeWebSocket.latest();
  ws.open();
  return { hook, ws };
}

describe("verification", () => {
  it("sends the Canvas ticket once, with the Turnstile token", () => {
    const { ws } = connected("ticket-1");
    expect(ws.url).toBe("wss://socket.example.test/");
    expect(ws.sent).toEqual([{ type: "verify", token: "turnstile-token", canvas_ticket: "ticket-1" }]);
  });

  it("omits the ticket field entirely in shared mode", () => {
    const { ws } = connected();
    expect(ws.sent[0]).toEqual({ type: "verify", token: "turnstile-token" });
    expect(Object.keys(ws.sent[0] as object)).not.toContain("canvas_ticket");
  });

  it("ignores an empty token and a second connect while one is open or connecting", () => {
    const hook = renderHook(() => useCanvasSocket("wss://x/"));
    act(() => hook.result.current.connect(""));
    expect(FakeWebSocket.instances).toHaveLength(0);
    act(() => hook.result.current.connect("a"));
    act(() => hook.result.current.connect("b")); // still CONNECTING
    FakeWebSocket.latest().open();
    act(() => hook.result.current.connect("c")); // OPEN
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("loads courses right after verification", () => {
    const { hook, ws } = connected();
    ws.receive({ status: "verified" });
    expect(hook.result.current.state.connected).toBe(true);
    expect(ws.sent.at(-1)).toEqual({ type: "download" });
  });

  it("shows the queue and starts the chat on its own when a slot frees", () => {
    const { hook, ws } = connected();
    ws.receive({ status: "queued", position: 2, eta_seconds: 90 });
    expect(hook.result.current.state.queue).toMatchObject({ position: 2 });
    expect(ws.sent).toHaveLength(1); // nothing but the verify frame while waiting
    ws.receive({ status: "verified" });
    expect(hook.result.current.state).toMatchObject({ connected: true, queue: null });
  });
});

describe("closing reasons", () => {
  it.each([
    [{ status: "verification_error", error: "Verification failed. Please try again." }, 1008],
    [{ status: "sign_in_error", error: "Your Canvas sign-in expired. Sign in again." }, 1008],
    [{ status: "connection_error", error: "Canvas AI could not start a chat. Try again shortly." }, 1011],
  ])("shows the server's reason for refusing the connection: %o", (frame, code) => {
    const { hook, ws } = connected();
    ws.receive(frame);
    expect(hook.result.current.state.messages).toEqual([]); // not shown as a chat error
    expect(hook.result.current.state.connectionError).toBe("");
    ws.serverClose(code);
    expect(hook.result.current.state).toMatchObject({ connected: false, connectionError: frame.error });
  });

  it("shows the session-expired reason even though the chat was verified", () => {
    const { hook, ws } = connected();
    ws.receive({ status: "verified" });
    ws.receive({ status: "session_expired", error: "Your chat session ended. Start a new session to continue." });
    expect(hook.result.current.state.messages).toEqual([]);
    ws.serverClose(1000);
    expect(hook.result.current.state.connectionError).toBe("Your chat session ended. Start a new session to continue.");
  });

  it("treats a request error after verification as a chat message, not a closing reason", () => {
    const { hook, ws } = connected();
    ws.receive({ status: "verified" });
    ws.receive({ error: "Canvas AI could not complete this request. Try again shortly." });
    expect(hook.result.current.state.messages.at(-1)).toMatchObject({ role: "error" });
    ws.serverClose(1006);
    expect(hook.result.current.state.connectionError).toBe("The connection closed. Try again.");
  });

  it("explains a capacity close and a plain close", () => {
    let { hook, ws } = connected();
    ws.serverClose(1013);
    expect(hook.result.current.state.connectionError).toBe("All chat sessions are in use. Try again shortly.");
    ({ hook, ws } = connected());
    ws.serverClose(1006);
    expect(hook.result.current.state.connectionError).toBe("The connection closed. Try again.");
  });

  it("closing before the socket opens is still reported", () => {
    const hook = renderHook(() => useCanvasSocket("wss://x/"));
    act(() => hook.result.current.connect("t"));
    FakeWebSocket.latest().serverClose(1006);
    expect(hook.result.current.state.connectionError).toBe("The connection closed. Try again.");
  });

  it("a Turnstile failure shows its own reason and retry clears it", () => {
    const hook = renderHook(() => useCanvasSocket("wss://x/"));
    act(() => hook.result.current.failVerification());
    expect(hook.result.current.state.connectionError).toBe("Cloudflare verification is unavailable. Try again.");
    act(() => hook.result.current.retryConnection());
    expect(hook.result.current.state.connectionError).toBe("");
  });

  it("can reconnect after a close, and a late close of the old socket is ignored", () => {
    const { hook, ws: first } = connected();
    first.receive({ status: "verified" });
    first.serverClose(1006);
    act(() => hook.result.current.connect("again"));
    const second = FakeWebSocket.latest();
    expect(second).not.toBe(first);
    second.open();
    second.receive({ status: "verified" });
    first.serverClose(1006); // a duplicate close event from the old socket
    expect(hook.result.current.state.connected).toBe(true);
  });

  it("closes the socket on unmount without dispatching afterwards", () => {
    const { hook, ws } = connected();
    hook.unmount();
    expect(ws.readyState).toBe(FakeWebSocket.CLOSING);
    expect(() => ws.serverClose(1000)).not.toThrow();
  });
});

describe("malformed frames", () => {
  it.each(["not json", "null", "5", '"text"', "true", "[]"])("ignores %s", (raw) => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const { hook, ws } = connected();
    const before = hook.result.current.state;
    expect(() => ws.receive(raw)).not.toThrow();
    expect(hook.result.current.state).toEqual(before);
    ws.receive({ status: "verified" });
    expect(hook.result.current.state.connected).toBe(true);
    expect(errors).not.toHaveBeenCalled();
  });
});

describe("sending", () => {
  it("refuses to send before verification or while an answer is pending", () => {
    const { hook, ws } = connected();
    let sent = true;
    act(() => { sent = hook.result.current.sendChat("too early"); });
    expect(sent).toBe(false);
    ws.receive({ status: "verified" });
    act(() => { sent = hook.result.current.sendChat("first"); });
    expect(sent).toBe(true);
    act(() => { sent = hook.result.current.sendChat("second"); });
    expect(sent).toBe(false);
    expect(ws.sent.filter((m) => (m as { type: string }).type === "chat")).toEqual([{ type: "chat", query: "first" }]);
  });
});
