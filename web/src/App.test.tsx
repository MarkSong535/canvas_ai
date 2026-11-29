// The page around the socket: Canvas sign-in in personal mode, the queue panel and retrying after a failure.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FakeWebSocket } from "./test/fakeWebSocket";

// Turnstile is a third-party widget: stand in with buttons that report a token or an error
vi.mock("./components/Turnstile", () => ({
  Turnstile: (props: { onToken: (token: string) => void; onError: () => void }) => (
    <div>
      <button type="button" onClick={() => props.onToken("turnstile-token")}>pass turnstile</button>
      <button type="button" onClick={props.onError}>fail turnstile</button>
    </div>
  ),
}));

async function renderApp({ personal = false, hash = "" } = {}) {
  vi.resetModules();
  vi.stubEnv("VITE_WS_ENDPOINT", "wss://socket.example.test/");
  vi.stubEnv("VITE_CANVAS_ACCOUNT_MODE", personal ? "personal" : "shared");
  window.history.replaceState(null, "", `/canvas/?v=1${hash}`);
  const { default: App } = await import("./App");
  render(<App />);
}

const pass = () => fireEvent.click(screen.getByText("pass turnstile"));
const verifyFrames = () => FakeWebSocket.instances.map((ws) => ws.sent[0]);

beforeEach(() => {
  FakeWebSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeWebSocket);
  Element.prototype.scrollIntoView ??= () => {};
});
afterEach(() => cleanup());

describe("shared mode", () => {
  it("goes straight to Turnstile and ignores a ticket in the URL", async () => {
    await renderApp({ hash: "#canvas_ticket=abc" });
    expect(screen.queryByText("Sign in with Canvas")).toBeNull();
    expect(window.location.hash).toBe("#canvas_ticket=abc"); // not ours to consume
    pass();
    FakeWebSocket.latest().open();
    expect(verifyFrames()).toEqual([{ type: "verify", token: "turnstile-token" }]);
  });

  it("shows the queue with a readable wait, then the chat", async () => {
    await renderApp();
    pass();
    const ws = FakeWebSocket.latest();
    ws.open();
    for (const [eta, text] of [[0, "0 sec"], [59, "59 sec"], [60, "1 min 0 sec"], [3725, "62 min 5 sec"]] as const) {
      ws.receive({ status: "queued", position: 4, eta_seconds: eta });
      expect(screen.getByRole("status").textContent).toBe("You’re #4 in line");
      expect(screen.getByText(`Estimated wait ${text}`)).toBeTruthy();
    }
    ws.receive({ status: "verified" });
    expect(screen.queryByText(/in line/)).toBeNull();
    expect(screen.queryByText("pass turnstile")).toBeNull();
  });

  it("shows why the chat ended and offers a fresh verification", async () => {
    await renderApp();
    pass();
    const ws = FakeWebSocket.latest();
    ws.open();
    ws.receive({ status: "verified" });
    ws.receive({ status: "session_expired", error: "Your chat session ended. Start a new session to continue." });
    ws.serverClose(1000);
    expect(screen.getByRole("status").textContent).toBe("Your chat session ended. Start a new session to continue.");
    fireEvent.click(screen.getByText("Try again"));
    pass();
    expect(FakeWebSocket.instances).toHaveLength(2);
  });
});

describe("personal mode", () => {
  it("asks for Canvas sign-in when there is no ticket", async () => {
    await renderApp({ personal: true });
    const link = screen.getByText("Sign in with Canvas") as HTMLAnchorElement;
    expect(link.href).toBe("https://socket.example.test/oauth/start");
    expect(screen.queryByText("pass turnstile")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("explains a failed sign-in and removes the marker from the URL", async () => {
    await renderApp({ personal: true, hash: "#canvas_sign_in=failed" });
    expect(screen.getByRole("status").textContent).toBe("Canvas sign-in didn’t finish. Try again.");
    expect(window.location.hash).toBe("");
    expect(window.location.pathname + window.location.search).toBe("/canvas/?v=1");
  });

  it("takes the ticket out of the URL at once and spends it on exactly one connection", async () => {
    await renderApp({ personal: true, hash: "#canvas_ticket=ticket-1" });
    expect(window.location.hash).toBe(""); // not left in history or shared links
    pass();
    const ws = FakeWebSocket.latest();
    ws.open();
    expect(verifyFrames()).toEqual([{ type: "verify", token: "turnstile-token", canvas_ticket: "ticket-1" }]);

    // The ticket is spent: after a refusal, retrying means signing in again
    ws.receive({ status: "sign_in_error", error: "Your Canvas sign-in expired. Sign in again." });
    ws.serverClose(1008);
    expect(screen.getByRole("status").textContent).toBe("Your Canvas sign-in expired. Sign in again.");
    fireEvent.click(screen.getByText("Try again"));
    expect(screen.getByText("Sign in with Canvas")).toBeTruthy();
    expect(screen.queryByText("pass turnstile")).toBeNull();
  });

  it("keeps an unsent ticket when Turnstile fails, so the retry needs no new sign-in", async () => {
    await renderApp({ personal: true, hash: "#canvas_ticket=ticket-2" });
    fireEvent.click(screen.getByText("fail turnstile"));
    expect(screen.getByRole("status").textContent).toBe("Cloudflare verification is unavailable. Try again.");
    expect(FakeWebSocket.instances).toHaveLength(0);
    fireEvent.click(screen.getByText("Try again"));
    expect(screen.queryByText("Sign in with Canvas")).toBeNull();
    pass();
    FakeWebSocket.latest().open();
    expect(verifyFrames()).toEqual([{ type: "verify", token: "turnstile-token", canvas_ticket: "ticket-2" }]);
  });

  it("never resends a spent ticket when the connection drops before verification", async () => {
    await renderApp({ personal: true, hash: "#canvas_ticket=ticket-3" });
    pass();
    act(() => FakeWebSocket.latest().serverClose(1006)); // dropped before it even opened
    fireEvent.click(screen.getByText("Try again"));
    expect(screen.getByText("Sign in with Canvas")).toBeTruthy();
  });
});
