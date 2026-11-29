import { useCallback, useEffect, useRef, useState } from "react";
import { Composer, type ComposerHandle } from "./components/Composer";
import { CourseModal } from "./components/CourseModal";
import { Header } from "./components/Header";
import { MessageList } from "./components/MessageList";
import { Turnstile } from "./components/Turnstile";
import { CANVAS_SIGN_IN_URL, PERSONAL_ACCOUNT_MODE, TURNSTILE_ACTION, TURNSTILE_SITEKEY, WS_ENDPOINT } from "./config";
import type { Course } from "./protocol";
import { useCanvasSocket } from "./useCanvasSocket";

// A short-lived message shown in place of the course status, e.g. after requesting a download
function useTransientText() {
  const [text, setText] = useState("");
  const timer = useRef<number | undefined>(undefined);
  const show = useCallback((value: string, durationMs?: number) => {
    window.clearTimeout(timer.current);
    setText(value);
    if (durationMs) timer.current = window.setTimeout(() => setText(""), durationMs);
  }, []);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  return [text, show] as const;
}

function formatWait(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  const remainder = seconds % 60;
  return minutes > 0 ? `${minutes} min ${remainder} sec` : `${remainder} sec`;
}

export default function App() {
  const composer = useRef<ComposerHandle>(null);
  const [signIn] = useState(() => new URLSearchParams(PERSONAL_ACCOUNT_MODE ? window.location.hash.slice(1) : ""));
  const canvasTicket = useRef(signIn.get("canvas_ticket") ?? undefined);
  const [signedIn, setSignedIn] = useState(Boolean(canvasTicket.current));
  const [modalOpen, setModalOpen] = useState(false);
  const [courseNote, showCourseNote] = useTransientText();

  const { state, connect, sendChat, escalate, newChat, downloadCourses, failVerification, retryConnection } = useCanvasSocket(WS_ENDPOINT);
  const { connected, pending, courses, coursesLoaded } = state;

  useEffect(() => {
    if (!connected) {
      setModalOpen(false);
      showCourseNote("");
    }
  }, [connected, showCourseNote]);

  useEffect(() => {
    if (signIn.has("canvas_ticket") || signIn.has("canvas_sign_in")) {
      window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
      signIn.delete("canvas_ticket");
    }
  }, [signIn]);

  let courseStatus = courseNote;
  if (!courseStatus) {
    if (!connected) courseStatus = "Reconnect to load courses";
    else if (state.courseError) courseStatus = "Course initialization failed. See error above.";
    else if (!coursesLoaded) courseStatus = "Loading courses…";
    else if (courses.length === 0) courseStatus = "No courses available";
    else courseStatus = `${courses.length} course${courses.length === 1 ? "" : "s"} ready`;
  }

  // Messages are memoized; keep the escalate handler's identity stable across renders
  const escalateRef = useRef(escalate);
  escalateRef.current = escalate;
  const onEscalate = useCallback((id: number) => escalateRef.current(id), []);

  const onDownload = (selected: Course[]) => {
    if (selected.length === 0) {
      showCourseNote("Please select at least one course.", 2500);
      return;
    }
    downloadCourses(selected);
    setModalOpen(false);
    showCourseNote(`Requested download for ${selected.length} course${selected.length === 1 ? "" : "s"}.`, 3000);
  };

  const closeModal = useCallback(() => setModalOpen(false), []);

  return (
    <>
      <div className="app">
        <Header
          connected={connected}
          badge={state.badge}
          canStartNew={connected && !pending}
          onNewChat={() => {
            newChat();
            composer.current?.focus();
          }}
        />
        {!connected && (
          <div className="verification-overlay">
            {state.connectionError ? (
              <div className="verification-panel">
                <p role="status">{state.connectionError}</p>
                <button type="button" className="new-chat-btn" onClick={() => {
                  // A ticket is cleared once sent; one still here (Turnstile failed first) can still be used
                  setSignedIn(Boolean(canvasTicket.current));
                  retryConnection();
                }}>Try again</button>
              </div>
            ) : state.queue ? (
              <div className="verification-panel">
                <h2 role="status">{`You’re #${state.queue.position} in line`}</h2>
                <p>Estimated wait {formatWait(state.queue.eta_seconds)}</p>
                <p>Keep this tab open. Your chat will start automatically.</p>
              </div>
            ) : PERSONAL_ACCOUNT_MODE && !signedIn ? (
              <div className="verification-panel">
                {signIn.has("canvas_sign_in") && <p role="status">Canvas sign-in didn’t finish. Try again.</p>}
                <a className="new-chat-btn" href={CANVAS_SIGN_IN_URL}>Sign in with Canvas</a>
              </div>
            ) : (
              <Turnstile sitekey={TURNSTILE_SITEKEY} action={TURNSTILE_ACTION} onToken={(token) => {
                const ticket = canvasTicket.current;
                canvasTicket.current = undefined;
                connect(token, ticket);
              }} onError={failVerification} />
            )}
          </div>
        )}
        <MessageList
          messages={state.messages}
          stream={state.stream}
          onSuggest={(text) => {
            if (!sendChat(text)) composer.current?.fill(text);
          }}
          onEscalate={onEscalate}
        />
        <Composer
          ref={composer}
          canSend={connected && !pending}
          onSend={sendChat}
          coursesEnabled={connected && !pending && coursesLoaded && courses.length > 0}
          courseStatus={courseStatus}
          onOpenCourses={() => setModalOpen(true)}
        />
      </div>
      {modalOpen && (
        <CourseModal courses={courses} canDownload={connected && !pending} onDownload={onDownload} onClose={closeModal} />
      )}
    </>
  );
}
