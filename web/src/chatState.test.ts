import { describe, expect, it } from "vitest";
import { initialState, reducer, type ChatState } from "./chatState";
import type { ServerMessage } from "./protocol";

const server = (state: ChatState, msg: unknown) => reducer(state, { kind: "server", msg: msg as ServerMessage });
const connected = server(initialState, { status: "verified" });

describe("queue and connection state", () => {
  it("shows the queue position while waiting", () => {
    const queued = server(initialState, { status: "queued", position: 3, eta_seconds: 1200 });
    expect(queued.queue).toEqual({ status: "queued", position: 3, eta_seconds: 1200 });
    expect(queued.badge).toBe("in queue");
    expect(queued.connected).toBe(false);
  });

  it("replaces an older queue update with a newer one", () => {
    let state = server(initialState, { status: "queued", position: 3, eta_seconds: 1200 });
    state = server(state, { status: "queued", position: 1, eta_seconds: 30 });
    expect(state.queue).toMatchObject({ position: 1, eta_seconds: 30 });
  });

  it("ignores a queued status without a position", () => {
    expect(server(initialState, { status: "queued" })).toBe(initialState);
  });

  it("clears the queue once verified", () => {
    const queued = server(initialState, { status: "queued", position: 1, eta_seconds: 5 });
    const state = server(queued, { status: "verified" });
    expect(state).toMatchObject({ connected: true, queue: null, badge: "connected" });
    expect(state.messages).toEqual([]);
  });

  it("notes a reconnection only when there are earlier messages", () => {
    const withHistory = reducer(connected, { kind: "send", text: "hi" });
    const closed = reducer(withHistory, { kind: "closed", error: "gone" });
    const again = server(closed, { status: "verified" });
    expect(again.messages.at(-1)).toMatchObject({ role: "note" });
  });

  it("drops the queue, the stream and the courses on close, keeping the reason", () => {
    let state = server(connected, { status: "course_list", courses: [{ id: 1 }] });
    state = reducer(state, { kind: "send", text: "hi" });
    state = reducer(state, { kind: "closed", error: "Your chat session ended." });
    expect(state).toMatchObject({
      connected: false, badge: "disconnected", connectionError: "Your chat session ended.", queue: null,
      pending: false, stream: null, courses: [], coursesLoaded: false, courseError: false,
    });
  });

  it("closing while queued forgets the place in line", () => {
    const queued = server(initialState, { status: "queued", position: 2, eta_seconds: 60 });
    expect(reducer(queued, { kind: "closed", error: "x" }).queue).toBeNull();
  });

  it("retry clears the error and the queue", () => {
    const closed = reducer(server(initialState, { status: "queued", position: 2, eta_seconds: 1 }), { kind: "closed", error: "x" });
    expect(reducer(closed, { kind: "retry" })).toMatchObject({ connectionError: "", queue: null, badge: "verifying…" });
  });

  it("keeps request errors after verification in the chat", () => {
    const state = server(reducer(connected, { kind: "send", text: "hi" }), {
      error: "Canvas AI could not complete this request. Try again shortly.",
    });
    expect(state.pending).toBe(false);
    expect(state.connectionError).toBe("");
    expect(state.messages.at(-1)).toMatchObject({ role: "error" });
  });
});
