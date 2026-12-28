// The agent's screen, live: what the application that the agent operates shows, while it works on it.
// The server sends the pictures one after another and the img element shows each as it comes. The view
// is a picture, so nothing in it can be clicked: watching never gets in the agent's way. The chat page
// shows it at the top of its right column; a chat without such a column shows it over the chat.
import React, { useEffect, useRef, useState } from "react";
import { IconButton, Tag } from "@carbon/react";
import { Close, Maximize, Minimize } from "@carbon/icons-react";
import * as api from "../api";
import { getCurrentThreadId } from "./threadState";
import "./AgentScreen.css";

/** What the view shows: one application of one conversation, and its connection to the pictures. */
export type ScreenView = {
  threadId: string;
  name: string;
  live: boolean;
  connection: number;
  broken: boolean;
};

/** The view after the server said which screens are open in a conversation. A session that opens, or
 * opens again, gets a new connection. When it ends, the view stays with its last picture. */
export function nextView(before: ScreenView | null, threadId: string, names: string[]): ScreenView | null {
  const same = before && before.threadId === threadId ? before : null;
  const name = same && names.includes(same.name) ? same.name : names[0];
  if (!name) return same && same.live ? { ...same, live: false } : same;
  if (same && same.name === name && same.live && !same.broken) return same;
  return { threadId, name, live: true, connection: (same?.connection ?? 0) + 1, broken: false };
}

export interface AgentScreenProps {
  agentId?: string;
  /** Changes when the chat shows another conversation. */
  scope: string;
  /** A turn of the conversation is under way. */
  sending: boolean;
  /** It stands in a column of the page. Otherwise it stands over the chat, at its top right. */
  docked?: boolean;
  /** The column it stands in is out of sight: no picture is fetched, and the server is still asked. */
  hidden?: boolean;
  /** Called when a screen goes live in the conversation shown: the session opened, or opened again. */
  onLive?: () => void;
}

export function AgentScreen({ agentId, scope, sending, docked = false, hidden = false, onLive }: AgentScreenProps) {
  const [view, setView] = useState<ScreenView | null>(null);
  const [closed, setClosed] = useState(false);
  const [large, setLarge] = useState(false);
  const liveRef = useRef(false);
  const askNowRef = useRef<() => void>(() => undefined);
  const onLiveRef = useRef(onLive);
  onLiveRef.current = onLive;

  // A screen that goes live is told once. Connecting again to a screen that stayed live is not news.
  const wasLiveRef = useRef(false);
  useEffect(() => {
    const live = Boolean(view?.live);
    if (live && !wasLiveRef.current) onLiveRef.current?.();
    wasLiveRef.current = live;
  }, [view]);

  // A view that was closed comes back with the next turn, and in another conversation.
  useEffect(() => {
    if (sending) setClosed(false);
  }, [sending]);
  useEffect(() => {
    setClosed(false);
  }, [scope]);

  // Which screens are open: twice a second while a turn runs, every five seconds while one is live, and
  // once when the conversation changes. An answer about a conversation the chat no longer shows is dropped.
  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const ask = async () => {
      window.clearTimeout(timer);
      const threadId = getCurrentThreadId();
      if (threadId) {
        try {
          const response = await api.getComputerUseScreens(threadId, agentId);
          const names: string[] = response.ok ? ((await response.json()).screens ?? []) : [];
          if (!cancelled && getCurrentThreadId() === threadId) setView((before) => nextView(before, threadId, names));
        } catch {
          // The next question is asked on time all the same.
        }
      } else if (!cancelled) {
        setView(null);
      }
      if (!cancelled && (sending || liveRef.current)) timer = window.setTimeout(ask, sending ? 500 : 5000);
    };
    askNowRef.current = () => void ask();
    void ask();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      askNowRef.current = () => undefined;
    };
  }, [agentId, scope, sending]);

  const threadId = getCurrentThreadId();
  const shown = view && view.threadId === threadId && !closed ? view : null;
  liveRef.current = Boolean(view?.live);
  if (!shown || hidden) return null;
  return (
    <aside
      className={`cuga-agent-screen${docked ? " cuga-agent-screen--docked" : ""}${large ? " cuga-agent-screen--large" : ""}`}
      aria-label="The agent's screen"
    >
      <header className="cuga-agent-screen__header">
        <div className="cuga-agent-screen__title">
          <h3>The agent's screen</h3>
          <span className="cuga-agent-screen__name" title={shown.name}>{shown.name}</span>
        </div>
        <Tag type={shown.live ? "green" : "gray"} size="sm">{shown.live ? "Live" : "Ended"}</Tag>
        <IconButton
          kind="ghost"
          size="sm"
          label={large ? "Make the view smaller" : "Make the view larger"}
          onClick={() => setLarge(!large)}
        >
          {large ? <Minimize /> : <Maximize />}
        </IconButton>
        <IconButton kind="ghost" size="sm" label="Close the view" onClick={() => setClosed(true)}>
          <Close />
        </IconButton>
      </header>
      <img
        key={`${shown.threadId}:${shown.name}:${shown.connection}`}
        className="cuga-agent-screen__picture"
        src={api.computerUseScreenUrl(shown.threadId, shown.name, shown.connection)}
        alt={`What ${shown.name} shows to the agent now`}
        draggable={false}
        onError={() => {
          // The pictures stopped coming while the session may still be open: ask, and connect again if it is.
          setView((before) => (before && before.connection === shown.connection ? { ...before, broken: true } : before));
          window.setTimeout(() => askNowRef.current(), 1000);
        }}
      />
    </aside>
  );
}

export default AgentScreen;
