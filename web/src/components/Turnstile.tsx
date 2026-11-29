// Cloudflare Turnstile challenge; its token is the WebSocket's admission ticket (redeemed once by the server).
import { useEffect, useRef } from "react";

type TurnstileApi = {
  render: (el: HTMLElement, options: Record<string, unknown>) => string;
  remove: (widgetId: string) => void;
};

declare global {
  interface Window {
    turnstile?: TurnstileApi;
    onCanvasTurnstileLoad?: () => void;
  }
}

const SCRIPT_SRC = "https://challenges.cloudflare.com/turnstile/v0/api.js?onload=onCanvasTurnstileLoad&render=explicit";

let scriptLoaded: Promise<TurnstileApi> | null = null;
function loadTurnstile(): Promise<TurnstileApi> {
  if (window.turnstile) return Promise.resolve(window.turnstile);
  scriptLoaded ??= new Promise((resolve, reject) => {
    const script = document.createElement("script");
    const fail = () => {
      window.clearTimeout(timeout);
      delete window.onCanvasTurnstileLoad;
      script.remove();
      scriptLoaded = null;
      reject(new Error("Could not load Turnstile"));
    };
    const timeout = window.setTimeout(fail, 15000);
    window.onCanvasTurnstileLoad = () => {
      if (!window.turnstile) return fail();
      window.clearTimeout(timeout);
      delete window.onCanvasTurnstileLoad;
      resolve(window.turnstile);
    };
    script.src = SCRIPT_SRC;
    script.async = true;
    script.onerror = fail;
    document.head.appendChild(script);
  });
  return scriptLoaded;
}


type Props = {
  sitekey: string;
  action: string;
  onToken: (token: string) => void;
  onError: () => void;
};

export function Turnstile(props: Props) {
  const el = useRef<HTMLDivElement>(null);
  const callbacks = useRef(props);
  callbacks.current = props;

  useEffect(() => {
    // Dev builds only: skip the challenge (e.g. against a local mock); ws_server.py rejects the placeholder token
    if (import.meta.env.DEV && import.meta.env.VITE_SKIP_TURNSTILE === "1") {
      callbacks.current.onToken("dev-skip");
      return;
    }
    let cancelled = false;
    let widgetId: string | undefined;
    loadTurnstile().then((turnstile) => {
      if (cancelled || !el.current) return;
      widgetId = turnstile.render(el.current, {
        sitekey: props.sitekey,
        action: props.action,
        callback: (token: string) => callbacks.current.onToken(token),
        retry: "never",
        "error-callback": () => callbacks.current.onError(),
        "timeout-callback": () => callbacks.current.onError(),
      });
    }).catch(() => {
      if (!cancelled) callbacks.current.onError();
    });
    return () => {
      cancelled = true;
      if (widgetId !== undefined) window.turnstile?.remove(widgetId);
    };
  }, [props.sitekey, props.action]);

  return <div ref={el} />;
}
