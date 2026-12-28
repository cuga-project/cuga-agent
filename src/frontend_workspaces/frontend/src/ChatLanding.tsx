import { ContentSkeleton } from "agentic_chat/LoadingState";
import React, { useState, useEffect, useLayoutEffect, useCallback, useRef } from "react";
import { useParams, useNavigate, useSearchParams } from "react-router-dom";
import * as api from "./api";
import { createDraftConversation, restoredServerThreadId } from "./draftConversation";
import { useAuth } from "./AuthContext";
import { PersonalKeyStatus } from "./PersonalKeyStatus";
import { useCarbonFeedback } from "./CarbonFeedback";
import { ConfigHeader } from "./ConfigHeader";
import CarbonChat from "./carbon-chat/CarbonChat";
import { AgentScreen } from "./carbon-chat/AgentScreen";
import type { ConfigNotice } from "./carbon-chat/customSendMessage";
import { MemoryWorkspace } from "./memory/MemoryWorkspace";
import { SupervisorRoster, type SupervisorMember } from "./SupervisorRoster";
import {
  IconButton,
  Tag,
  TreeView,
  TreeNode,
  ComposedModal,
  ModalHeader,
  ModalBody,
  ModalFooter,
  ToastNotification,
  Button,
  Accordion,
  AccordionItem,
  ContainedList,
  ContainedListItem,
  Tile,
  Layer,
  Stack,
  Dropdown,
  Tabs,
  TabList,
  Tab,
  TabPanels,
  TabPanel,
} from "@carbon/react";
import Markdown from "@carbon/ai-chat-components/es/react/markdown.js";
import {
  Add,
  TrashCan,
  Folder,
  FolderOpen,
  Settings,
  Application,
  ChevronRight,
  DocumentBlank,
  Chat,
  Time,
  SidePanelOpen,
  SidePanelClose,
  ChevronDown,
  ChevronUp,
  Download,
  Upload,
  Renew,
  Bot,
  Flow,
} from "@carbon/icons-react";
import { KnowledgeSidePanel } from "agentic_chat/KnowledgeSidePanel";
import type { SessionAttachmentSnapshot } from "./knowledge/useSessionKnowledgeAttachments";
import "./ChatLanding.css";

// ─── Types ────────────────────────────────────────────────────────────────────

interface ConversationThread {
  thread_id: string;
  latest_version: number;
  first_message: string;
  updated_at: string;
  status?: string;  // "new" | "active" | "legacy" | "external"
}

interface AppTool {
  name: string;
  description: string;
}

interface ChatAgentOption {
  id: string;
  name?: string;
  kind?: "single" | "supervisor";
  description?: string;
}

function renderChatAgentOption(agent: ChatAgentOption) {
  const isSupervisor = agent.kind === "supervisor";
  return (
    <span className="chat-agent-option">
      {isSupervisor ? (
        <Flow size={16} className="chat-agent-option-supervisor-icon" aria-hidden="true" />
      ) : (
        <Bot size={16} aria-hidden="true" />
      )}
      <span className="chat-agent-option-name">{agent.name?.trim() || agent.id}</span>
      {isSupervisor && <Tag type="purple" size="sm">Supervisor</Tag>}
    </span>
  );
}

interface AppConfig {
  appName: string;
  tools: AppTool[];
}

interface WorkspaceChild {
  label: string;
  type: "folder" | "file";
}

interface WorkspaceFolder {
  path: string;
  label: string;
  readOnly: boolean;
  children?: WorkspaceChild[];
}

interface FileNode {
  name: string;
  path: string;
  type: "file" | "directory";
  children?: FileNode[];
}

function collectDirectoryPaths(nodes: FileNode[]): Set<string> {
  const out = new Set<string>();
  const walk = (list: FileNode[]) => {
    for (const n of list) {
      if (n.type === "directory") {
        out.add(n.path);
        if (n.children?.length) walk(n.children);
      }
    }
  };
  walk(nodes);
  return out;
}

interface AgentConfig {
  name: string;
  description: string;
  configVersion?: number | string | null;
  kind?: "single" | "supervisor";
  supervisedAgents?: SupervisorMember[];
  apps: AppConfig[];
  workspaceFolders: WorkspaceFolder[];
}

const emptyAgentConfig = (agentId: string): AgentConfig => ({
  name: agentId,
  description: "",
  apps: [],
  workspaceFolders: [],
});

interface HomescreenConfig {
  isOn?: boolean;
  greeting?: string;
  starters?: string[];
}

type RightPanelSection = "configuration" | "workspace" | "knowledge" | "skills";

interface SkillInfo {
  name: string;
  description: string;
  requirements: string[];
  source: string;
}

interface DraftThreadState {
  serverIssued?: boolean;
  threadId: string | null;
  hasSentFirstMessage: boolean;
  updatedAt: string;
  agentId: string;
}

interface KnowledgePreviewModalState {
  attachment: SessionAttachmentSnapshot;
  content?: string;
  downloadUrl: string;
  isPdf: boolean;
}

const RIGHT_PANEL_META: Record<
  RightPanelSection,
  { title: string; subtitle: string; icon: React.ElementType; badgeClass: string; ariaLabel: string }
> = {
  configuration: {
    title: "Tools",
    subtitle: "Apps and tools available to this agent",
    icon: Settings,
    badgeClass: "agent-section-badge--configuration",
    ariaLabel: "Tools",
  },
  workspace: {
    title: "Workspace",
    subtitle: "Files available in the current workspace",
    icon: Folder,
    badgeClass: "agent-section-badge--workspace",
    ariaLabel: "Files",
  },
  knowledge: {
    title: "Knowledge",
    subtitle: "Agent and conversation documents for retrieval",
    icon: DocumentBlank,
    badgeClass: "agent-section-badge--knowledge",
    ariaLabel: "Knowledge",
  },
  skills: {
    title: "Skills",
    subtitle: "Installed automation workflows",
    icon: Application,
    badgeClass: "agent-section-badge--skills",
    ariaLabel: "Skills",
  },
};

// ─── Mock data ────────────────────────────────────────────────────────────────

const MOCK_AGENT_CONFIG: AgentConfig = {
  name: "CUGA Default Agent",
  description: "A general-purpose assistant with file-system access and web search capabilities.",
  apps: [
    {
      appName: "File System",
      tools: [
        { name: "read_file", description: "Read contents of a file" },
        { name: "write_file", description: "Write or update a file" },
        { name: "list_directory", description: "List files in a directory" },
        { name: "delete_file", description: "Delete a file permanently" },
      ],
    },
    {
      appName: "Web Search",
      tools: [
        { name: "web_search", description: "Search the web for information" },
        { name: "fetch_url", description: "Fetch and parse a web page" },
      ],
    },
    {
      appName: "Code Execution",
      tools: [
        { name: "run_python", description: "Execute a Python snippet" },
        { name: "run_bash", description: "Execute a Bash command" },
      ],
    },
  ],
  workspaceFolders: [
    {
      path: "/workspace/project-a",
      label: "project-a",
      readOnly: false,
      children: [
        { label: "src", type: "folder" },
        { label: "tests", type: "folder" },
        { label: "README.md", type: "file" },
        { label: "package.json", type: "file" },
      ],
    },
    {
      path: "/workspace/shared-docs",
      label: "shared-docs",
      readOnly: true,
      children: [
        { label: "specs", type: "folder" },
        { label: "guidelines.md", type: "file" },
      ],
    },
  ],
};

// ─── Responsive breakpoints ───────────────────────────────────────────────────

const BP_HIDE_RIGHT = 1100; // px — hide right panel below this
const BP_HIDE_LEFT = 768; // px — hide left panel below this
const DRAFT_THREAD_STORAGE_KEY = "cuga-demo-draft-thread";
const draftStorageKey = (agentId: string) => `${DRAFT_THREAD_STORAGE_KEY}:${agentId}`;

// ─── Helpers ──────────────────────────────────────────────────────────────────

const formatTimestamp = (isoString: string): string => {
  const utcString = isoString.endsWith("Z") ? isoString : `${isoString}Z`;
  const date = new Date(utcString);
  const now = new Date();
  const diffMs = now.getTime() - date.getTime();
  const diffSecs = Math.floor(diffMs / 1000);
  const diffMins = Math.floor(diffMs / 60000);
  const diffHours = Math.floor(diffMs / 3600000);
  const diffDays = Math.floor(diffMs / 86400000);

  if (diffSecs < 10) return "Just now";
  if (diffSecs < 60) return `${diffSecs}s ago`;
  if (diffMins < 60) return `${diffMins}m ago`;
  if (diffHours < 24) return `${diffHours}h ago`;
  if (diffDays < 7) return `${diffDays}d ago`;
  return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
};

const truncateText = (text: string, maxLength: number = 100): string => {
  if (text.length <= maxLength) return text;
  return text.substring(0, maxLength) + "...";
};

const TEXT_EXTENSIONS = [".txt", ".md", ".json", ".yaml", ".yml", ".log", ".csv", ".html", ".css", ".js", ".ts", ".py"];
const JSON_UPLOAD_SUFFIXES = [".json", ".jsonl", ".ndjson"];

const filterJsonUploadFiles = (files: File[]): File[] =>
  files.filter((file) => JSON_UPLOAD_SUFFIXES.some((suffix) => file.name.toLowerCase().endsWith(suffix)));

const createDraftThreadState = (agentId: string): DraftThreadState => ({
  threadId: null,  // issued by the server: thread_created on the first send, or created for an upload
  hasSentFirstMessage: false,
  updatedAt: new Date().toISOString(),
  agentId,
});

const loadDraftThreadState = (agentId: string): DraftThreadState | null => {
  if (typeof window === "undefined") return null;
  try {
    let raw = window.sessionStorage.getItem(draftStorageKey(agentId));
    if (!raw && agentId === "cuga-default") {
      raw = window.sessionStorage.getItem(DRAFT_THREAD_STORAGE_KEY);
    }
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<DraftThreadState>;
    if (parsed.hasSentFirstMessage === true) {
      window.sessionStorage.removeItem(draftStorageKey(agentId));
      return null;
    }
    return {
      threadId: restoredServerThreadId(parsed, agentId),
      serverIssued: parsed.serverIssued === true,
      hasSentFirstMessage: false,
      updatedAt: typeof parsed.updatedAt === "string" ? parsed.updatedAt : new Date().toISOString(),
      agentId,
    };
  } catch (error) {
    console.error("Failed to restore draft thread state:", error);
    window.sessionStorage.removeItem(draftStorageKey(agentId));
    return null;
  }
};

const persistDraftThreadState = (draftThread: DraftThreadState) => {
  if (typeof window === "undefined") return;
  window.sessionStorage.setItem(draftStorageKey(draftThread.agentId), JSON.stringify(draftThread));
};

const clearDraftThreadState = (agentId: string) => {
  if (typeof window === "undefined") return;
  window.sessionStorage.removeItem(draftStorageKey(agentId));
  if (agentId === "cuga-default") {
    window.sessionStorage.removeItem(DRAFT_THREAD_STORAGE_KEY);
  }
};

// ─── Inline style constants ───────────────────────────────────────────────────

// Opaque Carbon layer; desktop panels reserve space beside the conversation.
const panelStyle = (side: "left" | "right", headerH: number, width: string, visible: boolean): React.CSSProperties => ({
  position: "fixed",
  top: headerH,
  bottom: 0,
  [side]: 0,
  width,
  maxWidth: "100vw",
  visibility: visible ? "visible" : "hidden",
  zIndex: 200,
  display: "flex",
  flexDirection: "column",
  overflow: "hidden",
  background: "var(--cds-layer-01)",
  borderRight: side === "left" ? "1px solid var(--cds-border-subtle-01)" : undefined,
  borderLeft: side === "right" ? "1px solid var(--cds-border-subtle-01)" : undefined,
  // Slide in/out
  transform: visible ? "translateX(0)" : side === "left" ? "translateX(-100%)" : "translateX(100%)",
  transition: "transform 0.25s cubic-bezier(0.4, 0, 0.2, 1)",
  pointerEvents: visible ? "auto" : "none",
});

const panelHeader: React.CSSProperties = {
  padding: "1.5rem 1rem 1rem",
  borderBottom: "1px solid var(--cds-border-subtle-01)",
  flexShrink: 0,
  background: "transparent",
};

// ─── Component ────────────────────────────────────────────────────────────────

const CARBON_HEADER_HEIGHT = 48; // Carbon shell header default
const AGENT_SWITCHER_HEIGHT = 40; // Agent-switcher bar rendered directly below it
const LEFT_W = "18rem";
const RIGHT_W = "26rem";

export function ChatLanding() {
  const { confirm } = useCarbonFeedback();
  // Route-scoped agent (issue #101): /chat/:agentId chats against that agent (single or
  // supervisor); /chat with no param keeps the original cuga-default behavior. Set the
  // module-level agent id in a layout effect so postStream and conversation-* calls
  // carry the right X-Agent-ID before paint, without mutating module state during render.
  const { agentId: routeAgentId } = useParams<{ agentId?: string }>();
  const navigate = useNavigate();
  const { user, isLoading: authLoading, authorizationEnabled, personalKeysEnabled } = useAuth();
  const [agentRegistry, setAgentRegistry] = useState<boolean | null>(null);
  const [memoryEnabled, setMemoryEnabled] = useState(false);
  const [searchParams, setSearchParams] = useSearchParams();
  const activeView = memoryEnabled && searchParams.get("view") === "memory" ? "memory" : "chat";
  const setActiveView = useCallback((view: "chat" | "memory") => {
    const params = new URLSearchParams(searchParams);
    if ((params.get("view") === "memory" ? "memory" : "chat") === view) return;
    if (view === "memory") params.set("view", "memory");
    else params.delete("view");
    setSearchParams(params);
  }, [searchParams, setSearchParams]);
  const [focusedMemoryIds, setFocusedMemoryIds] = useState<string[]>([]);
  const [focusedMemoryRelationship, setFocusedMemoryRelationship] = useState<"used" | "saved">("used");
  const effectiveChatAgentId = agentRegistry === false ? "cuga-default" : (routeAgentId || "cuga-default");
  const canManageMemory =
    !authLoading &&
    (!authorizationEnabled || user?.canManage === true);
  useLayoutEffect(() => {
    api.setKnowledgeAgentId(effectiveChatAgentId);
  }, [effectiveChatAgentId]);
  const [availableAgents, setAvailableAgents] = useState<ChatAgentOption[]>([]);
  const chatAgentOptions: ChatAgentOption[] = availableAgents.length > 0
    ? [
        ...availableAgents.filter((agent) => agent.kind === "supervisor"),
        ...availableAgents.filter((agent) => agent.kind !== "supervisor"),
      ]
    : [{ id: effectiveChatAgentId }];
  const showAgentSwitcher = agentRegistry === true;
  const headerHeight = CARBON_HEADER_HEIGHT + (showAgentSwitcher ? AGENT_SWITCHER_HEIGHT : 0);

  useEffect(() => {
    let cancelled = false;
    api.getUiConfig()
      .then((c) => {
        if (cancelled) return;
        setAgentRegistry(!!c.agent_registry);
        setMemoryEnabled(!!c.evolve_memory_enabled);
        if (!c.agent_registry) {
          if (routeAgentId && routeAgentId !== "cuga-default") {
            navigate("/chat", { replace: true });
          }
          return;
        }
        return api.getAgents()
          .then((res) => (res.ok ? res.json() : null))
          .then((data) => {
            if (cancelled || !data?.agents) return;
            setAvailableAgents(data.agents);
            if (
              routeAgentId &&
              routeAgentId !== "cuga-default" &&
              !data.agents.some((a: { id: string }) => a.id === routeAgentId)
            ) {
              navigate("/chat", { replace: true });
            }
          });
      })
      .catch(() => {
        if (!cancelled) {
          setAgentRegistry(false);
          setMemoryEnabled(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [routeAgentId, navigate]);

  useEffect(() => {
    if (agentRegistry !== null && !memoryEnabled) {
      if (searchParams.get("view") === "memory") {
        const params = new URLSearchParams(searchParams);
        params.delete("view");
        setSearchParams(params, { replace: true });
      }
      setFocusedMemoryIds([]);
    }
  }, [agentRegistry, memoryEnabled, searchParams, setSearchParams]);

  const [draftThread, setDraftThread] = useState<DraftThreadState>(
    () => loadDraftThreadState(effectiveChatAgentId) ?? createDraftThreadState(effectiveChatAgentId),
  );
  const [windowW, setWindowW] = useState(window.innerWidth);
  const [leftOpen, setLeftOpen] = useState(true);
  const [rightOpen, setRightOpen] = useState(true);
  // A turn of the chat is under way: the agent's screen at the top of the right column is looked for meanwhile.
  const [chatSending, setChatSending] = useState(false);
  // A screen that goes live opens the right column, where it shows, when the window keeps that column beside
  // the chat. On a narrower window the column would cover the chat, so it stays as the person left it.
  const showTheAgentsScreen = useCallback(() => {
    if (window.innerWidth >= BP_HIDE_RIGHT) setRightOpen(true);
  }, []);
  const [threads, setThreads] = useState<ConversationThread[]>([]);
  const [loading, setLoading] = useState(true);
  const [selectedThreadId, setSelectedThreadId] = useState<string | null>(null);
  const [selectedThreadStatus, setSelectedThreadStatus] = useState<string | null>(null);
  const [selectedThreadUnavailable, setSelectedThreadUnavailable] = useState(false);
  const [configNotice, setConfigNotice] = useState<ConfigNotice | null>(null);
  const [activeThreadId, setActiveThreadId] = useState<string | null>(draftThread.threadId);
  const [rightSection, setRightSection] = useState<RightPanelSection>("workspace");
  const [knowledgeDocCount, setKnowledgeDocCount] = useState(0);
  const [knowledgeEnabled, setKnowledgeEnabled] = useState(false);
  const [agentKnowledgeEnabled, setAgentKnowledgeEnabled] = useState(false);
  const [sessionKnowledgeEnabled, setSessionKnowledgeEnabled] = useState(false);
  // Agent-level citations flag (default on — hides the per-session toggle
  // only when the operator explicitly disabled citations in Manage).
  const [citationsEnabled, setCitationsEnabled] = useState(true);
  const [sessionDocsVersion, setSessionDocsVersion] = useState(0);
  const [agentConfig, setAgentConfig] = useState<AgentConfig>(() => emptyAgentConfig(effectiveChatAgentId));
  const [homescreenConfig, setHomescreenConfig] = useState<HomescreenConfig | undefined>(undefined);
  const [configLoading, setConfigLoading] = useState(true);
  const [toastNotifications, setToastNotifications] = useState<Array<{ id: string; kind: "error" | "info" | "success" | "warning"; title: string; subtitle: string }>>([]);
  const [workspaceTree, setWorkspaceTree] = useState<FileNode[]>([]);
  const [workspaceExpandedDirs, setWorkspaceExpandedDirs] = useState<Set<string>>(() => new Set());
  const workspaceTreeDirPathsPrevRef = useRef<Set<string>>(new Set());
  const [workspaceTreeLoading, setWorkspaceTreeLoading] = useState(true);
  const [fileModal, setFileModal] = useState<{ path: string; content: string; name: string } | null>(null);
  const [knowledgePreviewModal, setKnowledgePreviewModal] = useState<KnowledgePreviewModalState | null>(null);
  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const [skillsLoading, setSkillsLoading] = useState(true);
  const [expandedSkills, setExpandedSkills] = useState<Set<string>>(new Set());
  const [workspaceDragOver, setWorkspaceDragOver] = useState(false);
  const workspaceFileInputRef = useRef<HTMLInputElement>(null);
  const prevChatAgentIdRef = useRef(effectiveChatAgentId);
  const chatAgentIdRef = useRef(effectiveChatAgentId);
  chatAgentIdRef.current = effectiveChatAgentId;
  // Bumped with every new draft, so a conversation created for an older draft is not applied to this one.
  const draftGenerationRef = useRef(0);
  const pendingConversationRef = useRef<ReturnType<typeof createDraftConversation> | null>(null);
  const selectedThreadIdRef = useRef(selectedThreadId);
  selectedThreadIdRef.current = selectedThreadId;
  // Bumped by "Remove all": a thread list requested before it must not bring the old threads back.
  const threadsGenerationRef = useRef(0);
  const threadsRequestSeqRef = useRef(0);

  useEffect(() => {
    if (prevChatAgentIdRef.current === effectiveChatAgentId) return;
    prevChatAgentIdRef.current = effectiveChatAgentId;
    const nextDraft =
      loadDraftThreadState(effectiveChatAgentId) ?? createDraftThreadState(effectiveChatAgentId);
    draftGenerationRef.current += 1;
    pendingConversationRef.current = null;
    setDraftThread(nextDraft);
    setSelectedThreadId(null);
    setSelectedThreadStatus(null);
    setSelectedThreadUnavailable(false);
    setConfigNotice(null);
    setActiveThreadId(nextDraft.threadId);
    setThreads([]);
    setLoading(true);
    setSessionDocsVersion((version) => version + 1);
    setKnowledgeDocCount(0);
    setHomescreenConfig(undefined);
    setWorkspaceTree([]);
    setWorkspaceExpandedDirs(new Set());
    setFileModal(null);
    setFocusedMemoryIds([]);
  }, [effectiveChatAgentId]);

  useEffect(() => {
    return () => {
      if (knowledgePreviewModal?.downloadUrl) {
        URL.revokeObjectURL(knowledgePreviewModal.downloadUrl);
      }
    };
  }, [knowledgePreviewModal]);

  // ── Responsive: auto-collapse on small screens ──────────────────────────────
  useEffect(() => {
    const onResize = () => {
      const w = window.innerWidth;
      setWindowW(w);
      if (w < BP_HIDE_LEFT) setLeftOpen(false);
      if (w < BP_HIDE_RIGHT) setRightOpen(false);
      if (w >= BP_HIDE_LEFT && w >= BP_HIDE_RIGHT) {
        setLeftOpen(true);
        setRightOpen(true);
      }
    };
    window.addEventListener("resize", onResize);
    onResize(); // run once on mount
    return () => window.removeEventListener("resize", onResize);
  }, []);


  // Toast notification helpers
  const addToast = useCallback((kind: "error" | "info" | "success" | "warning", title: string, subtitle: string) => {
    const id = `toast-${Date.now()}-${Math.random()}`;
    setToastNotifications((prev) => [...prev, { id, kind, title, subtitle }]);
    setTimeout(() => {
      setToastNotifications((prev) => prev.filter((t) => t.id !== id));
    }, 5000);
  }, []);

  const removeToast = useCallback((id: string) => {
    setToastNotifications((prev) => prev.filter((t) => t.id !== id));
  }, []);

  // ── Surface async flow fires in the web UI ──────────────────────────────────
  // A standing flow armed from the web chat fires later (cron/poll/push) with sink "web", which has
  // no channel to deliver to — so its answer would otherwise appear only in Studio → Runs. Poll the
  // runs feed and toast NEW web-sink fires (channel "web"/empty) with their output, so they surface
  // here too. Channel-armed flows already delivered to their channel, so they're skipped (no dupes).
  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setInterval> | null = null;
    const seen = new Set<string>();
    let primed = false;

    const RECENT_MS = 120000;            // on first load, still surface a fire from the last 2 min

    const isWebFire = (r: any): boolean =>
      r?.kind === "flow"
      && String(r?.status || "").toUpperCase() === "SUCCEEDED"
      && (!r?.channel || /(^|,|\s)web(\s|,|$)/i.test(String(r.channel)));

    const toastRun = async (r: any) => {
      let snippet = "";
      try {
        const d = await api.getEventsRunDetail(r.id);
        if (d.ok) snippet = String((await d.json())?.answer || "").slice(0, 140);
      } catch { /* detail is best-effort */ }
      if (cancelled) return;
      addToast(
        "info",
        `⚡ Flow fired · ${r.flow_name || r.agent || "flow"}`,
        snippet
          ? `${snippet}${snippet.length >= 140 ? "…" : ""}  ·  full output in Studio → Runs`
          : `${r.agent || "flow"} ran — see Studio → Runs for the output`,
      );
    };

    const poll = async () => {
      try {
        const res = await api.getEventsRuns();
        if (!res.ok) return;
        const runs: any[] = (await res.json())?.runs ?? [];
        const fires = runs.filter(isWebFire);
        if (!primed) {                       // first pass: mark history seen, but still toast a very
          primed = true;                     // recent fire (so opening the chat right after one shows it)
          const now = Date.now();
          for (const r of fires) {
            seen.add(r.id);
            const t = Date.parse(r.finished_at || r.started_at || "");
            if (!Number.isNaN(t) && now - t < RECENT_MS) await toastRun(r);
          }
          return;
        }
        for (const r of fires) {
          if (seen.has(r.id)) continue;
          seen.add(r.id);
          await toastRun(r);
        }
      } catch { /* never let polling break the chat */ }
    };

    // Only poll when the events layer is mounted; vanilla CUGA → getEventsStatus() is null.
    api.getEventsStatus().then((s) => {
      if (cancelled || !s) return;
      poll();
      timer = setInterval(poll, 25000);
    }).catch(() => {});
    return () => { cancelled = true; if (timer) clearInterval(timer); };
  }, [addToast]);

  const currentChatThreadId = activeThreadId;
  /** Same resolver as `threadId` on `CarbonChat` — stream, sandbox workspace, and session knowledge must match. */
  const effectiveChatThreadId = selectedThreadId ?? currentChatThreadId;
  const workspaceThreadRef = useRef(effectiveChatThreadId);
  useLayoutEffect(() => {
    workspaceThreadRef.current = effectiveChatThreadId;
  }, [effectiveChatThreadId]);

  const refreshKnowledgeDocCount = useCallback(
    async (threadId: string | null) => {
      if (!knowledgeEnabled || (!agentKnowledgeEnabled && !sessionKnowledgeEnabled)) {
        setKnowledgeDocCount(0);
        return;
      }
      try {
        const [agentDocsResponse, sessionDocsResponse] = await Promise.all([
          agentKnowledgeEnabled ? api.listKnowledgeDocuments() : Promise.resolve(null),
          // A new chat has no session documents yet: count the agent's only.
          sessionKnowledgeEnabled && threadId
            ? api.listSessionKnowledgeDocuments(threadId)
            : Promise.resolve(null),
        ]);

        const agentDocs = agentDocsResponse && agentDocsResponse.ok
          ? (((await agentDocsResponse.json()).documents ?? []) as Array<unknown>)
          : [];
        const sessionDocs = sessionDocsResponse && sessionDocsResponse.ok
          ? (((await sessionDocsResponse.json()).documents ?? []) as Array<unknown>)
          : [];

        setKnowledgeDocCount(agentDocs.length + sessionDocs.length);
      } catch (error) {
        console.error("Failed to refresh knowledge doc count:", error);
      }
    },
    [agentKnowledgeEnabled, knowledgeEnabled, sessionKnowledgeEnabled],
  );

  useEffect(() => {
    if (!draftThread.hasSentFirstMessage && selectedThreadId == null) {
      persistDraftThreadState(draftThread);
      return;
    }
    clearDraftThreadState(draftThread.agentId);
  }, [draftThread, selectedThreadId]);

  useEffect(() => {
    if (selectedThreadId == null) {
      setActiveThreadId(draftThread.threadId);
    }
  }, [draftThread.threadId, selectedThreadId]);

  useEffect(() => {
    void refreshKnowledgeDocCount(effectiveChatThreadId ?? null);
  }, [effectiveChatThreadId, refreshKnowledgeDocCount, sessionDocsVersion]);

  const handleSessionDocsChanged = useCallback(() => {
    setSessionDocsVersion((version) => version + 1);
  }, []);

  const createAndActivateDraftThread = useCallback(() => {
    const nextDraft = createDraftThreadState(effectiveChatAgentId);
    draftGenerationRef.current += 1;
    pendingConversationRef.current = null;
    setDraftThread(nextDraft);
    setSelectedThreadId(null);
    setSelectedThreadStatus(null);
    setSelectedThreadUnavailable(false);
    setConfigNotice(null);
    setActiveThreadId(nextDraft.threadId);
    setSessionDocsVersion((version) => version + 1);
    return nextDraft;
  }, [effectiveChatAgentId]);

  const handleStreamError = useCallback((status: number, error?: string) => {
    if (status === 404) {
      // Thread no longer exists — remove from sidebar and start fresh
      addToast("warning", "Conversation unavailable", "This conversation is no longer available.");
      if (selectedThreadId) {
        setThreads((prev) => prev.filter((t) => t.thread_id !== selectedThreadId));
      }
      createAndActivateDraftThread();
    } else if (status === 409) {
      if (error === "conflict") {
        // Inline notice — handled via a toast here, isReadonly not set
        addToast("warning", "Response still running", "Another response is still running in this conversation. Try again in a moment.");
      } else if (error === "unavailable") {
        setSelectedThreadUnavailable(true);
      } else {
        // Any other 409 (e.g. from a proxy): never leave the message unanswered.
        addToast("warning", "Couldn't send", "This message could not be sent. Try again in a moment.");
      }
    }
  }, [addToast, createAndActivateDraftThread, selectedThreadId]);

  const clearDraftSessionFiles = useCallback(
    async (threadId: string) => {
      if (!knowledgeEnabled || !sessionKnowledgeEnabled) return;
      try {
        const res = await api.deleteSessionKnowledgeCollection(threadId);
        if (!res.ok) {
          console.error(`Failed to delete session knowledge collection for draft ${threadId}:`, res.statusText);
          addToast("warning", "Draft cleanup incomplete", "The draft knowledge collection could not be removed.");
        }
      } catch (error) {
        console.error("Failed to clear draft session knowledge collection:", error);
        addToast("warning", "Draft cleanup incomplete", "The draft knowledge collection could not be removed.");
      }
    },
    [addToast, knowledgeEnabled, sessionKnowledgeEnabled],
  );

  // ── Thread helpers ──────────────────────────────────────────────────────────
  const refreshThreads = useCallback(async () => {
    const agentId = effectiveChatAgentId;
    const generation = threadsGenerationRef.current;
    // Two refreshes in one generation can answer out of order; only the newest may apply.
    const requestSeq = ++threadsRequestSeqRef.current;
    try {
      const convs = await api.getConversations(agentId);
      if (
        requestSeq === threadsRequestSeqRef.current &&
        agentId === chatAgentIdRef.current &&
        generation === threadsGenerationRef.current
      ) {
        setThreads(
          convs.map((c) => ({
            thread_id: c.id,
            latest_version: 0,
            first_message: c.title || c.preview || "",
            updated_at: c.timestamp ? new Date(c.timestamp).toISOString() : new Date().toISOString(),
            status: c.status,
          }))
        );
      }
    } catch (err) {
      console.error("Error fetching threads:", err);
    }
  }, [effectiveChatAgentId]);

  const handleThreadChange = useCallback(
    async (threadId: string) => {
      setActiveThreadId(threadId);
      if (!draftThread.hasSentFirstMessage && (draftThread.threadId === null || threadId === draftThread.threadId)) {
        setDraftThread((prev) => ({
          ...prev,
          threadId: threadId,
          hasSentFirstMessage: true,
          updatedAt: new Date().toISOString(),
        }));
      }
      if (threadId !== selectedThreadId) {
        setSelectedThreadId(threadId);
        // Move the thread to top of sidebar after a successful send
        setThreads((prev) => {
          const existing = prev.find((t) => t.thread_id === threadId);
          if (!existing) return prev;
          return [existing, ...prev.filter((t) => t.thread_id !== threadId)];
        });
      }
      // An approval can complete the already selected conversation.
      void refreshThreads();
    },
    [draftThread.hasSentFirstMessage, draftThread.threadId, selectedThreadId, refreshThreads],
  );

  const handleSelectThread = useCallback((threadId: string) => {
    const thread = threads.find((t) => t.thread_id === threadId);
    setSelectedThreadId(threadId);
    setSelectedThreadStatus(thread?.status || null);
    setSelectedThreadUnavailable(false);
    setConfigNotice(null);
  }, [threads]);

  const handleRemoveAll = async () => {
    if (!await confirm("Remove all conversations? This cannot be undone.", "Remove all conversations")) return;
    try {
      if (!draftThread.hasSentFirstMessage && draftThread.threadId) {
        await clearDraftSessionFiles(draftThread.threadId);
      }
      const toDelete = threads;
      // Switch away first: the workspace panel polls the active thread, and a
      // poll landing while it is being deleted brings its sandbox kernel back.
      threadsGenerationRef.current += 1;
      setThreads([]);
      createAndActivateDraftThread();
      const results = await Promise.allSettled(
        toDelete.map((t) => api.deleteConversation(t.thread_id, effectiveChatAgentId)),
      );
      const failed = results.filter((r) => r.status === "rejected" || !r.value.ok).length;
      // Show what is still there, also over a list fetched while the deletes ran.
      // No thread is re-selected, so no kernel comes back.
      await refreshThreads();
      if (failed) {
        addToast("error", "Error", `Failed to remove ${failed} of ${toDelete.length} conversations.`);
      }
    } catch (err) {
      console.error(err);
      addToast("error", "Error", "Failed to remove conversations.");
    }
  };

  // Fetch agent configuration
  useEffect(() => {
    let cancelled = false;
    setConfigLoading(true);
    setAgentConfig(emptyAgentConfig(effectiveChatAgentId));
    (async () => {
      try {
        const agentId = effectiveChatAgentId;
        const isDraft = false; // Use published config for chat landing

        const [contextRes, toolsListRes, manageRes] = await Promise.all([
          api.getAgentContext(),
          api.getToolsList(isDraft, agentId),
          api.getManageConfig(false, agentId),
        ]);
        if (cancelled) return;

        let agentName = "CUGA Default Agent";
        let agentDescription = "A general-purpose assistant with configured tools and workspace access.";
        let configVersion: number | string | null = null;
        // Only the default agent context comes from /api/agent/context (the single global
        // published agent). A route-scoped agentId always wins over that fallback.
        let agentIdFallback = agentId;

        if (contextRes.ok) {
          const contextData = await contextRes.json();
          if (cancelled) return;
          if (!routeAgentId) {
            agentIdFallback = contextData.agent_id ?? agentIdFallback;
          }
          if (agentId === "cuga-default") configVersion = contextData.config_version ?? null;
          const kEnabled = contextData.knowledge_enabled ?? false;
          const agentKEnabled = contextData.agent_level_knowledge_enabled ?? false;
          const sessionKEnabled = contextData.session_level_knowledge_enabled ?? false;
          setKnowledgeEnabled(kEnabled);
          setAgentKnowledgeEnabled(agentKEnabled);
          setSessionKnowledgeEnabled(sessionKEnabled);
          setCitationsEnabled(contextData.citations_enabled ?? true);
          api.setKnowledgeAgentId(agentIdFallback);

          // Eagerly fetch doc count so it's available on first render.
          if (kEnabled && agentKEnabled) {
            try {
              const docsRes = await api.listKnowledgeDocuments();
              if (!cancelled && docsRes.ok) {
                const docsData = await docsRes.json();
                setKnowledgeDocCount((docsData.documents ?? []).length);
              }
            } catch { /* will be retried by refreshKnowledgeDocCount effect */ }
          }
        }

        let manageData: { version?: number | string; config?: { agent?: { name?: string; description?: string; kind?: "single" | "supervisor" }; supervisor?: { subAgents?: SupervisorMember[] }; homescreen?: { isOn?: boolean; greeting?: string; starters?: string[] } } } | null = null;
        if (manageRes.ok) {
          manageData = await manageRes.json();
          configVersion = manageData?.version ?? (agentId === "cuga-default" ? configVersion : null);
          const ag = manageData?.config?.agent;
          if (ag && typeof ag === "object") {
            if (ag.name && String(ag.name).trim()) {
              agentName = String(ag.name).trim();
            }
            if (ag.description != null && String(ag.description).trim()) {
              agentDescription = String(ag.description).trim();
            }
          }
          const hs = manageData?.config?.homescreen;
          if (hs && typeof hs === "object") {
            setHomescreenConfig({
              isOn: hs.isOn ?? true,
              greeting: hs.greeting,
              starters: Array.isArray(hs.starters) ? hs.starters.slice(0, 4) : undefined,
            });
          }
        }

        // Get tools from tools/list endpoint and group by app
        let apps: AppConfig[] = [];
        if (toolsListRes.ok) {
          const toolsData = await toolsListRes.json();
          const tools = toolsData.tools || [];
          
          if (tools.length > 0) {
            // Group tools by their app field
            const toolsByApp = new Map<string, AppTool[]>();
            
            tools.forEach((tool: any) => {
              const appName = tool.app || "Unknown App";
              if (!toolsByApp.has(appName)) {
                toolsByApp.set(appName, []);
              }
              toolsByApp.get(appName)!.push({
                name: tool.name,
                description: tool.description || "No description available",
              });
            });
            
            // Convert map to apps array
            apps = [];
            toolsByApp.forEach((tools, appName) => {
              apps.push({
                appName,
                tools,
              });
            });
          }
        } else {
          const errorMsg = `Failed to load tools list (${toolsListRes.status} ${toolsListRes.statusText})`;
          addToast("warning", "Tools Load Warning", errorMsg);
        }

        if (manageRes.ok && manageData) {
          const hs = manageData.config?.homescreen;
          const knowledgeConfig = (manageData as any).config?.knowledge;
          if (hs && typeof hs === "object") {
            setHomescreenConfig({
              isOn: hs.isOn ?? true,
              greeting: hs.greeting,
              starters: Array.isArray(hs.starters) ? hs.starters.slice(0, 4) : undefined,
            });
          }
          if (knowledgeConfig && typeof knowledgeConfig === "object") {
            setKnowledgeEnabled(knowledgeConfig.enabled ?? false);
            setAgentKnowledgeEnabled(knowledgeConfig.agent_level_enabled ?? false);
            setSessionKnowledgeEnabled(knowledgeConfig.session_level_enabled ?? false);
            setCitationsEnabled(knowledgeConfig.citations_enabled ?? true);
          }
        }

        const config: AgentConfig = {
          name: agentName,
          description: agentDescription,
          configVersion,
          kind: manageData?.config?.agent?.kind ?? "single",
          supervisedAgents: manageData?.config?.supervisor?.subAgents ?? [],
          apps,
          workspaceFolders: MOCK_AGENT_CONFIG.workspaceFolders, // TODO: Get from API if available
        };
        
        if (cancelled) return;
        setAgentConfig(config);
      } catch (err) {
        if (cancelled) return;
        const errorMsg = err instanceof Error ? err.message : "Network error loading agent configuration";
        addToast("error", "Configuration Load Error", errorMsg);
        console.error("Error fetching agent config:", err);
      } finally {
        if (!cancelled) setConfigLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [addToast, effectiveChatAgentId, routeAgentId]);

  useEffect(() => {
    let cancelled = false;
    const agentId = effectiveChatAgentId;
    const generation = threadsGenerationRef.current;
    (async () => {
      try {
        const convs = await api.getConversations(agentId);
        if (cancelled || generation !== threadsGenerationRef.current) return;
        setThreads(
          convs.map((c) => ({
            thread_id: c.id,
            latest_version: 0,
            first_message: c.title || c.preview || "",
            updated_at: c.timestamp ? new Date(c.timestamp).toISOString() : new Date().toISOString(),
            status: c.status,
          }))
        );
      } catch (err) {
        if (cancelled) return;
        const errorMsg = err instanceof Error ? err.message : "Network error loading conversation threads";
        addToast("error", "Threads Load Error", errorMsg);
        console.error(err);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [addToast, effectiveChatAgentId]);

  useEffect(() => {
    (async () => {
      try {
        const res = await api.getSkills();
        if (!res.ok) {
          console.error(`Failed to load skills (${res.status} ${res.statusText})`);
        } else {
          const data = await res.json();
          setSkills(data.skills || []);
        }
      } catch (err) {
        console.error("Failed to load skills:", err);
      } finally {
        setSkillsLoading(false);
      }
    })();
  }, []);

  const fetchWorkspaceTree = useCallback(async (forceRefresh = false) => {
    const isCurrent = () => workspaceThreadRef.current === effectiveChatThreadId;
    try {
      if (forceRefresh) setWorkspaceTreeLoading(true);
      const res = await api.getWorkspaceTree(effectiveChatThreadId || undefined, effectiveChatAgentId, forceRefresh);
      if (res.ok) {
        const data = await res.json();
        if (!isCurrent()) return;
        setWorkspaceTree(data.tree || []);
      } else if (forceRefresh && isCurrent()) {
        addToast("warning", "Workspace refresh failed", `${res.status} ${res.statusText}`);
      }
    } catch (err) {
      console.error("Error fetching workspace tree:", err);
      if (forceRefresh && isCurrent()) {
        addToast("error", "Workspace refresh failed", err instanceof Error ? err.message : "Unknown error");
      }
    } finally {
      if (isCurrent()) setWorkspaceTreeLoading(false);
    }
  }, [addToast, effectiveChatThreadId, effectiveChatAgentId]);

  useEffect(() => {
    fetchWorkspaceTree();
    const interval = setInterval(fetchWorkspaceTree, 2500);
    return () => clearInterval(interval);
  }, [fetchWorkspaceTree]);

  useEffect(() => {
    workspaceTreeDirPathsPrevRef.current = new Set();
    setWorkspaceExpandedDirs(new Set());
    setWorkspaceTree([]);
    setWorkspaceTreeLoading(true);
  }, [effectiveChatThreadId]);

  useEffect(() => {
    const valid = collectDirectoryPaths(workspaceTree);
    const prevValid = workspaceTreeDirPathsPrevRef.current;
    setWorkspaceExpandedDirs((expanded) => {
      const next = new Set<string>();
      for (const p of expanded) {
        if (valid.has(p)) next.add(p);
      }
      for (const p of valid) {
        if (!prevValid.has(p)) next.add(p);
      }
      return next;
    });
    workspaceTreeDirPathsPrevRef.current = valid;
  }, [workspaceTree]);

  const handleWorkspaceDirToggle = useCallback((path: string, ...args: unknown[]) => {
    const first = args[0];
    const second = args[1];
    let nextExpanded: boolean | undefined;
    if (typeof first === "boolean") {
      nextExpanded = first;
    } else if (second && typeof second === "object" && second !== null && "isExpanded" in second) {
      nextExpanded = Boolean((second as { isExpanded?: boolean }).isExpanded);
    }
    if (typeof nextExpanded !== "boolean") return;
    setWorkspaceExpandedDirs((prev) => {
      const next = new Set(prev);
      if (nextExpanded) next.add(path);
      else next.delete(path);
      return next;
    });
  }, []);

  const totalTools = agentConfig.apps.reduce((s, a) => s + a.tools.length, 0);

  const handleFileClick = useCallback(async (node: FileNode) => {
    if (node.type !== "file") return;
    const isTextFile = TEXT_EXTENSIONS.some((ext) => node.name.toLowerCase().endsWith(ext));
    if (!isTextFile) {
      addToast("info", "Preview not available", "Only text and markdown files can be previewed.");
      return;
    }
    try {
      const res = await api.getWorkspaceFile(node.path, effectiveChatThreadId || undefined, effectiveChatAgentId);
      if (res.ok) {
        const data = await res.json();
        setFileModal({ path: node.path, content: data.content, name: node.name });
      } else {
        addToast("error", "Failed to load file", res.statusText);
      }
    } catch (err) {
      addToast("error", "Error loading file", err instanceof Error ? err.message : "Unknown error");
    }
  }, [addToast, effectiveChatThreadId, effectiveChatAgentId]);

  const handleWorkspaceFileDownload = useCallback(
    async (node: FileNode) => {
      if (node.type !== "file") return;
      try {
        const res = await api.getWorkspaceDownload(node.path, effectiveChatThreadId || undefined, effectiveChatAgentId);
        if (!res.ok) {
          addToast("error", "Download failed", res.statusText || `HTTP ${res.status}`);
          return;
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = node.name;
        a.click();
        URL.revokeObjectURL(url);
      } catch (err) {
        addToast("error", "Download failed", err instanceof Error ? err.message : "Unknown error");
      }
    },
    [addToast, effectiveChatThreadId, effectiveChatAgentId],
  );

  const draftConversation = useCallback(() => {
    if (draftThread.agentId !== effectiveChatAgentId) {
      throw new DOMException("Agent changed before creating conversation", "AbortError");
    }
    if (!pendingConversationRef.current) {
      const generation = draftGenerationRef.current;
      const agentId = effectiveChatAgentId;
      pendingConversationRef.current = createDraftConversation(
        draftThread.threadId,
        (id) => api.validateConversation(id, agentId),
        async () => (await api.createConversation(agentId)).id,
        (id) => {
          if (generation !== draftGenerationRef.current || chatAgentIdRef.current !== agentId) return;
          setDraftThread((prev) => ({ ...prev, threadId: id, serverIssued: true }));
          if (selectedThreadIdRef.current === null) setActiveThreadId(id);
        },
      );
    }
    return pendingConversationRef.current;
  }, [draftThread.agentId, draftThread.threadId, effectiveChatAgentId]);

  // Validate restored IDs without creating a conversation just by opening the page.
  useEffect(() => {
    if (draftThread.agentId !== effectiveChatAgentId || selectedThreadId
      || !draftThread.threadId || draftThread.hasSentFirstMessage) return;
    let cancelled = false;
    const threadId = draftThread.threadId;
    void draftConversation().validate().then((id) => {
      if (!cancelled && id === null) {
        setDraftThread((prev) => prev.threadId === threadId ? { ...prev, threadId: null, serverIssued: false } : prev);
        setActiveThreadId((prev) => prev === threadId ? null : prev);
      }
    }).catch((error) => console.error("Failed to validate draft conversation:", error));
    return () => { cancelled = true; };
  }, [draftConversation, draftThread.agentId, draftThread.hasSentFirstMessage, draftThread.threadId, effectiveChatAgentId, selectedThreadId]);

  // Both uploads and sending wait for the same in-flight creation/validation.
  const conversationIdForUpload = useCallback(async (): Promise<string> => {
    if (selectedThreadId) return selectedThreadId;
    return draftConversation().resolve();
  }, [selectedThreadId, draftConversation]);

  const conversationIdBeforeSend = useCallback(async (beforePublish?: (id: string) => void): Promise<string | null> => {
    if (selectedThreadId) return selectedThreadId;
    return draftConversation().prepareSend(beforePublish);
  }, [selectedThreadId, draftConversation]);

  const handleWorkspaceUpload = useCallback(
    async (files: File[]) => {
      let uploadThreadId: string;
      try {
        uploadThreadId = await conversationIdForUpload();
      } catch {
        addToast("error", "Upload unavailable", "Could not start a conversation for this upload.");
        return;
      }
      try {
        await Promise.all(
          files.map(async (file) => {
            const res = await api.uploadWorkspaceFile(file, uploadThreadId, effectiveChatAgentId);
            if (!res.ok) {
              let detail = res.statusText;
              try {
                const body = await res.json();
                detail = body.detail || detail;
              } catch {
                // ignore
              }
              throw new Error(`${file.name}: ${detail}`);
            }
          }),
        );
        addToast("success", "Upload complete", `${files.length} file${files.length !== 1 ? "s" : ""} uploaded to workspace/uploads/`);
        await fetchWorkspaceTree();
      } catch (err) {
        addToast("error", "Upload failed", err instanceof Error ? err.message : "Unknown error");
      }
    },
    [addToast, conversationIdForUpload, effectiveChatAgentId, fetchWorkspaceTree],
  );

  const handleWorkspaceFileInputChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const files = e.target.files ? Array.from(e.target.files) : [];
      if (files.length > 0) {
        void handleWorkspaceUpload(files);
      }
      e.target.value = "";
    },
    [handleWorkspaceUpload],
  );

  const closeKnowledgePreviewModal = useCallback(() => {
    setKnowledgePreviewModal((current) => {
      if (current?.downloadUrl) {
        URL.revokeObjectURL(current.downloadUrl);
      }
      return null;
    });
  }, []);

  const handlePreviewKnowledgeAttachment = useCallback(async (attachment: SessionAttachmentSnapshot) => {
    try {
      const response = await api.getKnowledgeDocumentFile(
        attachment.scope,
        attachment.knowledge_filename,
        attachment.scope === "session" ? (effectiveChatThreadId || undefined) : undefined,
      );
      if (!response.ok) {
        addToast("error", "Preview unavailable", response.statusText || "Failed to load attachment.");
        return;
      }

      const blob = await response.blob();
      const lowerName = attachment.display_name.toLowerCase();
      const downloadUrl = URL.createObjectURL(blob);

      if (lowerName.endsWith(".pdf")) {
        setKnowledgePreviewModal({
          attachment,
          downloadUrl,
          isPdf: true,
        });
        return;
      }

      const isTextFile = TEXT_EXTENSIONS.some((ext) => lowerName.endsWith(ext));
      if (isTextFile) {
        const content = await blob.text();
        setKnowledgePreviewModal({
          attachment,
          content,
          downloadUrl,
          isPdf: false,
        });
        return;
      }

      const anchor = document.createElement("a");
      anchor.href = downloadUrl;
      anchor.download = attachment.display_name;
      anchor.click();
      URL.revokeObjectURL(downloadUrl);
    } catch (error) {
      addToast("error", "Preview unavailable", error instanceof Error ? error.message : "Unknown error");
    }
  }, [addToast, effectiveChatThreadId]);

  const renderFileNode = useCallback(
    (node: FileNode) => {
      const isDir = node.type === "directory";
      const dirOpen = isDir && workspaceExpandedDirs.has(node.path);
      return (
        <TreeNode
          key={node.path}
          id={node.path}
          label={
            isDir ? (
              <span
                className="chat-landing-workspace-tree-name"
                style={{
                  fontSize: "0.875rem",
                  color: "var(--cds-text-primary)",
                }}
              >
                {node.name}
              </span>
            ) : (
              <span className="chat-landing-workspace-tree-row">
                <span
                  className="chat-landing-workspace-tree-filename"
                  style={{
                    cursor: "pointer",
                    fontSize: "0.875rem",
                    color: "var(--cds-text-primary)",
                  }}
                  role="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    handleFileClick(node);
                  }}
                >
                  {node.name}
                </span>
                <IconButton
                  className="chat-landing-workspace-tree-download"
                  label={`Download ${node.name}`}
                  kind="ghost"
                  size="sm"
                  onClick={(e) => {
                    e.stopPropagation();
                    void handleWorkspaceFileDownload(node);
                  }}
                >
                  <Download size={14} />
                </IconButton>
              </span>
            )
          }
          renderIcon={isDir ? (dirOpen ? FolderOpen : Folder) : DocumentBlank}
          isExpanded={isDir ? dirOpen : false}
          onToggle={isDir ? (first: unknown, second?: unknown) => handleWorkspaceDirToggle(node.path, first, second) : undefined}
        >
          {isDir && node.children?.map((child) => renderFileNode(child))}
        </TreeNode>
      );
    },
    [handleFileClick, handleWorkspaceDirToggle, handleWorkspaceFileDownload, workspaceExpandedDirs],
  );

  const handleToggleLeft = () => {
    setActiveView("chat");
    setLeftOpen((v) => !v);
    if (windowW < BP_HIDE_RIGHT) setRightOpen(false);
  };
  const handleToggleWorkspace = () => {
    setActiveView("chat");
    if (windowW < BP_HIDE_RIGHT) setLeftOpen(false);
    setRightSection("workspace");
    setRightOpen(true);
  };
  const handleToggleKnowledge = () => {
    setActiveView("chat");
    if (windowW < BP_HIDE_RIGHT) setLeftOpen(false);
    setRightSection("knowledge");
    setRightOpen(true);
  };
  const handleToggleConfiguration = () => {
    setActiveView("chat");
    if (windowW < BP_HIDE_RIGHT) setLeftOpen(false);
    setRightSection("configuration");
    setRightOpen(true);
  };
  const handleToggleSkills = () => {
    setActiveView("chat");
    if (windowW < BP_HIDE_RIGHT) setLeftOpen(false);
    setRightSection("skills");
    setRightOpen(true);
  };
  const activeKnowledgeThreadId = effectiveChatThreadId;
  const isSupervisor = agentConfig.kind === "supervisor";
  const FlowIcon = isSupervisor ? Flow : Application;
  const configurationMeta = isSupervisor ? { ...RIGHT_PANEL_META.configuration, title: "Supervised agents", subtitle: "Published agents available for delegation", icon: Flow, ariaLabel: "Agents" } : RIGHT_PANEL_META.configuration;
  const sectionCounts: Record<RightPanelSection, number> = {
    configuration: isSupervisor ? (agentConfig.supervisedAgents ?? []).length : totalTools,
    workspace: workspaceTree.length,
    knowledge: knowledgeDocCount,
    skills: skills.length,
  };
  const rightSections: { id: RightPanelSection; label: string }[] = [
    { id: "configuration", label: isSupervisor ? "Agents" : "Tools" },
    { id: "workspace", label: "Files" },
    { id: "knowledge", label: "Knowledge" },
    ...(skills.length > 0 ? [{ id: "skills" as const, label: "Skills" }] : []),
  ];
  useEffect(() => {
    if (rightSection === "skills" && !skillsLoading && skills.length === 0) setRightSection("workspace");
  }, [rightSection, skillsLoading, skills.length]);
  const activeSectionMeta = rightSection === "configuration" ? configurationMeta : RIGHT_PANEL_META[rightSection];
  const ActiveSectionIcon = activeSectionMeta.icon;

  return (
    <div className={`chat-landing ${leftOpen ? "chat-landing--left-open" : ""} ${rightOpen ? "chat-landing--right-open" : ""}`}
      style={{ "--chat-header-height": `${headerHeight}px`, "--chat-left-width": LEFT_W, "--chat-right-width": RIGHT_W } as React.CSSProperties}>
        <ConfigHeader agentId={effectiveChatAgentId} actions={!showAgentSwitcher && activeView === "chat" ? [
          { label: leftOpen ? "Close conversations" : "Open conversations", icon: <Chat size={20} />, expanded: leftOpen, controls: "chat-conversations-panel", onClick: handleToggleLeft },
          { label: rightOpen ? "Close agent panel" : "Open agent panel", icon: <SidePanelOpen size={20} style={{ transform: "scaleX(-1)" }} />, expanded: rightOpen, controls: "chat-agent-details-panel", onClick: () => {
            if (windowW < BP_HIDE_RIGHT) setLeftOpen(false);
            setRightOpen((open) => !open);
          } },
        ] : undefined} />

        {showAgentSwitcher && <div
          className="chat-agent-toolbar"
          style={{ top: CARBON_HEADER_HEIGHT, height: AGENT_SWITCHER_HEIGHT }}
        >
          <Dropdown
            id="chat-agent-switcher"
            type="inline"
            className="chat-agent-switcher"
            titleText="Agent"
            label={renderChatAgentOption({ id: effectiveChatAgentId })}
            hideLabel
            size="sm"
            items={chatAgentOptions}
            selectedItem={chatAgentOptions.find((agent) => agent.id === effectiveChatAgentId)}
            itemToString={(agent) => agent
              ? `${agent.name?.trim() || agent.id}${agent.kind === "supervisor" ? " (Supervisor)" : ""}`
              : ""}
            itemToElement={renderChatAgentOption}
            renderSelectedItem={renderChatAgentOption}
            onChange={({ selectedItem }) => {
              const nextId = selectedItem?.id;
              if (nextId && nextId !== effectiveChatAgentId) {
                navigate(`${nextId === "cuga-default" ? "/chat" : `/chat/${encodeURIComponent(nextId)}`}${activeView === "memory" ? "?view=memory" : ""}`);
              }
            }}
          />
          {activeView === "chat" && <div className="chat-agent-toolbar__actions">
            <IconButton kind="ghost" size="sm" label={leftOpen ? "Close conversations" : "Open conversations"}
              aria-expanded={leftOpen} aria-controls="chat-conversations-panel" onClick={handleToggleLeft}><Chat /></IconButton>
            <IconButton kind="ghost" size="sm" label={rightOpen ? "Close agent panel" : "Open agent panel"}
              aria-expanded={rightOpen} aria-controls="chat-agent-details-panel" onClick={() => {
                if (windowW < BP_HIDE_RIGHT) setLeftOpen(false);
                setRightOpen((open) => !open);
              }}><SidePanelOpen style={{ transform: "scaleX(-1)" }} /></IconButton>
          </div>}
        </div>}

      {activeView === "memory" && memoryEnabled && (
        <div
          id="main-content" tabIndex={-1} className="memory-workspace-shell"
          style={{ marginTop: headerHeight, height: `calc(100dvh - ${headerHeight}px)` }}
        >
          <MemoryWorkspace
            agentId={effectiveChatAgentId}
            agentName={agentConfig.name}
            canManage={canManageMemory}
            focusEntityIds={focusedMemoryIds}
            focusRelationship={focusedMemoryRelationship}
            onClearFocus={() => setFocusedMemoryIds([])}
            onClose={() => setActiveView("chat")}
            onOpenConversation={(threadId) => {
              const thread = threads.find((t) => t.thread_id === threadId);
              setSelectedThreadId(threadId);
              setSelectedThreadStatus(thread?.status || null);
              setSelectedThreadUnavailable(false);
              setConfigNotice(null);
              setActiveView("chat");
            }}
          />
        </div>
      )}
      {/* Keep the chat instance and its active stream alive while viewing memory. */}
        <div role="main" id={activeView === "memory" && memoryEnabled ? undefined : "main-content"} tabIndex={-1} className="chat-content-area" hidden={activeView === "memory" && memoryEnabled} style={{ display: activeView === "memory" && memoryEnabled ? "none" : undefined, position: "relative", height: `calc(100dvh - ${headerHeight}px)` }}>
          {/* Conversations from before session continuity, or started outside the web UI, are read-only */}
          {(selectedThreadStatus === "legacy" || selectedThreadStatus === "external") && (
            <div style={{
              padding: "0.75rem 1rem",
              background: "var(--cds-layer-accent-01, #e0e0e0)",
              borderBottom: "1px solid var(--cds-border-subtle-01)",
              fontSize: "0.8125rem",
              color: "var(--cds-text-secondary)",
            }}>
              {selectedThreadStatus === "external"
                ? "This conversation was started outside the web UI (API or extension) and can't be continued here. Start a new conversation to keep going."
                : "This conversation was created before conversations could be continued. Start a new conversation to keep going."}
            </div>
          )}
          {/* The saved state of this conversation cannot be loaded */}
          {selectedThreadUnavailable && (
            <div style={{
              padding: "0.75rem 1rem",
              background: "var(--cds-notification-background-warning, #fdf6dd)",
              borderBottom: "1px solid var(--cds-border-subtle-01)",
              fontSize: "0.8125rem",
              color: "var(--cds-text-primary)",
              display: "flex",
              alignItems: "center",
              gap: "0.75rem",
            }}>
              <span style={{ flex: 1 }}>
                This conversation&apos;s saved state can&apos;t be loaded. You can still read it, but you&apos;ll need to start a new conversation to continue.
              </span>
              <Button kind="tertiary" size="sm" onClick={() => createAndActivateDraftThread()}>
                New chat
              </Button>
            </div>
          )}
          {/* The agent configuration changed since the conversation last ran */}
          {configNotice && (
            <div style={{
              padding: "0.75rem 1rem",
              background: configNotice === "pending_cancelled"
                ? "var(--cds-notification-background-warning, #fdf6dd)"
                : "var(--cds-notification-background-info, #edf5ff)",
              borderBottom: "1px solid var(--cds-border-subtle-01)",
              fontSize: "0.8125rem",
              color: "var(--cds-text-primary)",
              display: "flex",
              alignItems: "center",
              gap: "0.75rem",
            }}>
              <span style={{ flex: 1 }} role="status">
                {configNotice === "pending_cancelled"
                  ? "A pending approval was cancelled because the agent\u2019s configuration changed."
                  : "This agent\u2019s configuration was updated since your last message. Replies now use the latest version."}
              </span>
              <Button kind="ghost" size="sm" onClick={() => setConfigNotice(null)}>
                Dismiss
              </Button>
            </div>
          )}
          <CarbonChat
            agentId={effectiveChatAgentId}
            contained={true}
            threadId={effectiveChatThreadId}
            attachmentScope="session"
            knowledgeEnabled={knowledgeEnabled}
            sessionKnowledgeEnabled={sessionKnowledgeEnabled}
            isReadonly={selectedThreadStatus === "legacy" || selectedThreadStatus === "external" || selectedThreadUnavailable}
            onThreadChange={handleThreadChange}
            onRestart={createAndActivateDraftThread}
            homescreen={homescreenConfig}
            sessionDocsVersion={sessionDocsVersion}
            onSessionDocsChanged={handleSessionDocsChanged}
            resolveThreadId={conversationIdForUpload}
            prepareThreadId={conversationIdBeforeSend}
            onOpenKnowledge={handleToggleKnowledge}
            onOpenMemoryUsage={memoryEnabled ? (entityIds, relationship) => {
              setFocusedMemoryRelationship(relationship);
              setFocusedMemoryIds(entityIds);
              setActiveView("memory");
            } : undefined}
            onPreviewKnowledgeAttachment={handlePreviewKnowledgeAttachment}
            onStreamError={handleStreamError}
            onConfigNotice={setConfigNotice}
            onSendingChange={setChatSending}
            showAgentScreen={false}
          />
        </div>

      {/* ══════════════════════════════════════════════════════════════════════
          LEFT PANEL — docked on desktop, dismissible on smaller screens
          ══════════════════════════════════════════════════════════════════════ */}
      {activeView === "chat" && (
        <aside id="chat-conversations-panel" aria-label="Conversations" style={panelStyle("left", headerHeight, LEFT_W, leftOpen)}>
          {/* Header */}
          <div style={panelHeader}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
              <div style={{ display: "flex", alignItems: "center", gap: "0.625rem" }}>
                <Chat size={20} style={{ color: "var(--cds-interactive)", flexShrink: 0 }} />
                <div>
                  <p style={{ fontSize: "0.875rem", fontWeight: 600, margin: 0, color: "var(--cds-text-primary)" }}>
                    Conversations
                  </p>
                  <p style={{ fontSize: "0.75rem", color: "var(--cds-text-secondary)", margin: "0.2rem 0 0" }}>
                    {loading ? "Loading…" : `${threads.length} thread${threads.length !== 1 ? "s" : ""}`}
                  </p>
                </div>
              </div>

              <div style={{ display: "flex", gap: "0.25rem", alignItems: "center" }}>
                <IconButton
                  label="New conversation"
                  kind="ghost"
                  size="sm"
                  onClick={async () => {
                    if (!draftThread.hasSentFirstMessage && draftThread.threadId) {
                      await clearDraftSessionFiles(draftThread.threadId);
                    }
                    createAndActivateDraftThread();
                  }}
                >
                  <Add />
                </IconButton>
                <IconButton
                  label="Remove all"
                  kind="ghost"
                  size="sm"
                  onClick={handleRemoveAll}
                  disabled={threads.length === 0}
                >
                  <TrashCan />
                </IconButton>
                <IconButton label="Close panel" kind="ghost" size="sm" onClick={() => setLeftOpen(false)}>
                  <SidePanelClose />
                </IconButton>
              </div>
            </div>

            {effectiveChatThreadId && (
              <div className="cds--visually-hidden">
                <Time size={12} style={{ color: "var(--cds-text-secondary)" }} />
                <code style={{ fontSize: "0.75rem", color: "var(--cds-text-secondary)", fontFamily: "monospace" }}>
                  {effectiveChatThreadId}
                </code>
              </div>
            )}
          </div>

          {/* Thread list */}
          <div className="chat-panel-scroll" style={{ flex: 1, overflowY: "auto" }}>
            {loading ? (
              <ContentSkeleton label="Loading conversations…" rows={4} />
            ) : threads.length === 0 ? (
              <div
                style={{
                  padding: "3rem 1rem",
                  textAlign: "center",
                  color: "var(--cds-text-secondary)",
                  fontSize: "0.875rem",
                }}
              >
                <Chat size={32} style={{ opacity: 0.25, display: "block", margin: "0 auto 0.75rem" }} />
                No conversations yet.
                <br />
                Start a new chat to begin.
              </div>
            ) : (
              threads.map((thread) => {
                const isActive = selectedThreadId === thread.thread_id;
                return (
                  <button
                    key={thread.thread_id}
                    type="button"
                    aria-current={isActive ? "true" : undefined}
                    onClick={() => { handleSelectThread(thread.thread_id); if (windowW < BP_HIDE_LEFT) setLeftOpen(false); }}
                    style={{
                      display: "block",
                      width: "100%",
                      textAlign: "left",
                      background: isActive ? "rgba(var(--cds-interactive-rgb, 15,98,254), 0.08)" : "transparent",
                      border: "none",
                      borderLeft: isActive ? "3px solid var(--cds-interactive)" : "3px solid transparent",
                      borderBottom: "1px solid var(--cds-border-subtle-00)",
                      padding: "0.75rem 1rem",
                      cursor: "pointer",
                      transition: "background 0.12s",
                    }}
                    onMouseEnter={(e) => {
                      if (!isActive) (e.currentTarget as HTMLButtonElement).style.background = "rgba(0,0,0,0.04)";
                    }}
                    onMouseLeave={(e) => {
                      if (!isActive) (e.currentTarget as HTMLButtonElement).style.background = "transparent";
                    }}
                  >
                    <p
                      style={{
                        margin: 0,
                        fontSize: "0.875rem",
                        fontWeight: isActive ? 600 : 400,
                        color: "var(--cds-text-primary)",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {thread.first_message || "Untitled conversation"}
                    </p>
                    <div style={{ marginTop: "0.25rem", display: "flex", alignItems: "center", gap: "0.375rem" }}>
                      <Time size={10} style={{ color: "var(--cds-text-secondary)" }} />
                      <span style={{ fontSize: "0.75rem", color: "var(--cds-text-secondary)" }}>
                        {formatTimestamp(thread.updated_at)}
                      </span>
                      {isActive && (
                        <Tag type="blue" size="sm" style={{ marginLeft: "auto" }}>
                          active
                        </Tag>
                      )}
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </aside>
      )}

      {/* ══════════════════════════════════════════════════════════════════════
          RIGHT PANEL — agent details and workspace
          ══════════════════════════════════════════════════════════════════════ */}
      {activeView === "chat" && (
        <aside id="chat-agent-details-panel" aria-label="Agent details" style={panelStyle("right", headerHeight, RIGHT_W, rightOpen)}>
          {/* Agent identity header */}
          <div style={panelHeader}>
            <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between" }}>
              <div style={{ display: "flex", alignItems: "flex-start", gap: "0.625rem" }}>
                <FlowIcon
                  size={20}
                  style={{ flexShrink: 0, marginTop: "0.125rem", color: "var(--cds-interactive)" }}
                />
                <div>
                  <p style={{ fontSize: "0.875rem", fontWeight: 600, margin: 0, color: "var(--cds-text-primary)" }}>
                    {agentConfig.name}
                  </p>
                  <p
                    style={{
                      fontSize: "0.75rem",
                      color: "var(--cds-text-secondary)",
                      margin: "0.2rem 0 0",
                      lineHeight: 1.4,
                    }}
                  >
                    {agentConfig.description}
                  </p>
                  {agentConfig.configVersion != null && (
                    <div style={{ marginTop: "0.5rem", display: "flex", alignItems: "center", gap: "0.375rem" }}>
                      <Tag type="gray" size="sm">
                        Config v{agentConfig.configVersion}
                      </Tag>
                    </div>
                  )}
                </div>
              </div>
              <IconButton label="Close panel" kind="ghost" size="sm" onClick={() => setRightOpen(false)}>
                <SidePanelClose />
              </IconButton>
            </div>
          </div>

          <AgentScreen
            docked
            agentId={effectiveChatAgentId}
            scope={effectiveChatThreadId ?? ""}
            sending={chatSending}
            hidden={!rightOpen}
            onLive={showTheAgentsScreen}
          />

          <div
            className="agent-info-panel"
            style={{ flex: 1, display: "flex", flexDirection: "column", overflow: "hidden" }}
          >
            <Tabs selectedIndex={Math.max(0, rightSections.findIndex((section) => section.id === rightSection))}
              onChange={({ selectedIndex }) => setRightSection(rightSections[selectedIndex].id)}>
              <TabList className="agent-section-tabs" aria-label="Agent details sections">
                {rightSections.map((section) => <Tab key={section.id}>{section.label}</Tab>)}
              </TabList>
              <div className="agent-detail-panels"><TabPanels>
                {rightSections.map((section) => <TabPanel key={section.id} className="agent-detail-tab-panel">
                  {section.id === rightSection && (

            <div className="agent-section-content">
              <div className="agent-section-header">
                <div className="agent-section-header__icon">
                  <ActiveSectionIcon size={18} />
                </div>
                <div className="agent-section-header__copy">
                  <div className="agent-section-header__title-row">
                    <h3>{activeSectionMeta.title}</h3>
                    <Tag size="sm" type="gray">
                      {sectionCounts[rightSection]}
                    </Tag>
                  </div>
                  <p>{activeSectionMeta.subtitle}</p>
                </div>
              </div>

              <Layer level={2} style={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}>
                <div className="chat-panel-scroll" style={{ flex: 1, overflowY: "auto", minHeight: 0 }}>
              {rightSection === "configuration" && configLoading && <ContentSkeleton label="Loading agent details…" />}
              {rightSection === "configuration" && !configLoading && isSupervisor && (
                <SupervisorRoster members={agentConfig.supervisedAgents ?? []} agents={availableAgents} />
              )}
              {rightSection === "configuration" && !configLoading && !isSupervisor && personalKeysEnabled && authorizationEnabled && user !== null && (
                <PersonalKeyStatus
                  agentId={effectiveChatAgentId}
                  loadingFallback={<ContentSkeleton label="Loading your keys…" rows={2} />}
                />
              )}
              {rightSection === "configuration" && !configLoading && !isSupervisor && (
                <div style={{ padding: "1rem" }}>
                  <Accordion>
                    {agentConfig.apps.map((app) => (
                      <AccordionItem
                        key={app.appName}
                        title={
                          <div style={{ display: "flex", alignItems: "center", gap: "0.75rem", width: "100%" }}>
                            <Application size={14} style={{ color: "var(--cds-interactive)", flexShrink: 0 }} />
                            <span style={{ fontWeight: 600, color: "var(--cds-text-primary)", flex: 1 }}>
                              {app.appName}
                            </span>
                            <Tag type="teal" size="sm">
                              {app.tools.length} tool{app.tools.length !== 1 ? "s" : ""}
                            </Tag>
                          </div>
                        }
                      >
                        <ContainedList>
                          {app.tools.map((tool) => (
                            <ContainedListItem
                              key={tool.name}
                              renderIcon={ChevronRight}
                            >
                              <div>
                                <code
                                  style={{
                                    fontSize: "0.75rem",
                                    fontWeight: 600,
                                    color: "var(--cds-text-primary)",
                                    display: "block",
                                  }}
                                >
                                  {tool.name}
                                </code>
                                <span
                                  style={{
                                    fontSize: "0.75rem",
                                    color: "var(--cds-text-secondary)",
                                    lineHeight: 1.4,
                                    display: "block",
                                    wordBreak: "break-word"
                                  }}
                                  title={tool.description}
                                >
                                  {truncateText(tool.description, 120)}
                                </span>
                              </div>
                            </ContainedListItem>
                          ))}
                        </ContainedList>
                      </AccordionItem>
                    ))}
                  </Accordion>
                </div>
              )}

              {rightSection === "workspace" && (
                <div
                  className={`chat-landing-workspace-panel${workspaceDragOver ? " chat-landing-workspace-panel--drag-over" : ""}`}
                  style={{ padding: "1rem", position: "relative", minHeight: "12rem" }}
                  onDragEnter={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    if (e.dataTransfer?.types.includes("Files")) setWorkspaceDragOver(true);
                  }}
                  onDragLeave={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    const rect = e.currentTarget.getBoundingClientRect();
                    const { clientX: x, clientY: y } = e;
                    if (x < rect.left || x > rect.right || y < rect.top || y > rect.bottom) {
                      setWorkspaceDragOver(false);
                    }
                  }}
                  onDragOver={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                  }}
                  onDrop={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    setWorkspaceDragOver(false);
                    const files = filterJsonUploadFiles(Array.from(e.dataTransfer.files));
                    if (files.length > 0) void handleWorkspaceUpload(files);
                  }}
                >
                <div style={{ display: "flex", justifyContent: "flex-end", gap: "0.25rem", marginBottom: "0.75rem" }}>
                  <input
                    ref={workspaceFileInputRef}
                    type="file"
                    accept=".json,.jsonl,.ndjson"
                    multiple
                    style={{ display: "none" }}
                    onChange={handleWorkspaceFileInputChange}
                  />
                  <IconButton
                    label="Upload JSON files"
                    kind="ghost"
                    size="sm"
                    onClick={() => workspaceFileInputRef.current?.click()}
                  >
                    <Upload size={16} />
                  </IconButton>
                  <IconButton
                    label="Refresh workspace"
                    kind="ghost"
                    size="sm"
                    onClick={() => void fetchWorkspaceTree(true)}
                  >
                    <Renew size={16} />
                  </IconButton>
                </div>
                {workspaceTreeLoading ? (
                  <div style={{ padding: "1rem" }}>
                    <ContentSkeleton label="Loading workspace files…" rows={4} />
                  </div>
                ) : workspaceTree.length === 0 ? (
                  <div
                    style={{
                      padding: "2rem 1rem",
                      textAlign: "center",
                      color: "var(--cds-text-secondary)",
                      fontSize: "0.875rem",
                    }}
                  >
                    <Folder size={32} style={{ opacity: 0.25, display: "block", margin: "0 auto 0.75rem" }} />
                    No workspace files.
                    <br />
                    <span style={{ fontSize: "0.75rem" }}>
                      Upload JSON files — they appear under workspace/uploads/
                    </span>
                  </div>
                ) : (
                  <TreeView label="Workspace" hideLabel className="chat-landing-workspace-tree">
                    {workspaceTree.map((node) => renderFileNode(node))}
                  </TreeView>
                )}
                {workspaceDragOver && (
                  <div className="chat-landing-workspace-drag-overlay">
                    Drop JSON files here to upload
                  </div>
                )}
                </div>
              )}

              {rightSection === "knowledge" && (
                <KnowledgeSidePanel
                  inline={true}
                  isOpen={true}
                  onToggle={handleToggleWorkspace}
                  threadId={activeKnowledgeThreadId}
                  resolveThreadId={conversationIdForUpload}
                  sessionDocsVersion={sessionDocsVersion}
                  onSessionDocsChanged={() => {
                    handleSessionDocsChanged();
                    setRightSection("knowledge");
                  }}
                  onDocCountChanged={setKnowledgeDocCount}
                  knowledgeEnabled={knowledgeEnabled}
                  agentKnowledgeEnabled={agentKnowledgeEnabled}
                  sessionKnowledgeEnabled={sessionKnowledgeEnabled}
                  citationsEnabled={citationsEnabled}
                  agentLabel={agentConfig.name}
                />
              )}

              {rightSection === "skills" && (
                <div style={{ padding: "1rem" }}>
                {skillsLoading ? (
                  <div style={{ padding: "1rem" }}>
                    <ContentSkeleton label="Loading skills…" />
                  </div>
                ) : skills.length === 0 ? (
                  <div
                    style={{
                      padding: "3rem 1rem",
                      textAlign: "center",
                      color: "var(--cds-text-secondary)",
                      fontSize: "0.875rem",
                    }}
                  >
                    <Application size={40} style={{ opacity: 0.3, display: "block", margin: "0 auto 1rem" }} />
                    <p style={{ margin: 0 }}>No skills installed</p>
                    <p style={{ margin: "0.5rem 0 0 0", fontSize: "0.75rem" }}>Skills will appear here once configured</p>
                  </div>
                ) : (
                  <Stack gap={4}>
                    {skills.map((skill) => {
                      const isExpanded = expandedSkills.has(skill.name);
                      const descLength = skill.description?.length || 0;
                      const shouldTruncate = descLength > 100;
                      const displayDesc = isExpanded || !shouldTruncate
                        ? skill.description
                        : truncateText(skill.description || "", 100);

                      return (
                        <Tile
                          key={skill.name}
                          style={{ padding: 0, overflow: "hidden", borderRadius: "4px" }}
                        >
                          {/* Header */}
                          <div
                            style={{
                              background: "var(--cds-layer-02)",
                              padding: "1rem",
                              display: "flex",
                              alignItems: "center",
                              justifyContent: "space-between",
                              gap: "0.75rem",
                            }}
                          >
                            <div style={{ display: "flex", alignItems: "center", gap: "0.75rem", flex: 1, minWidth: 0 }}>
                              <div
                                style={{
                                  width: "32px",
                                  height: "32px",
                                  borderRadius: "4px",
                                  background: "var(--cds-interactive-01)",
                                  display: "flex",
                                  alignItems: "center",
                                  justifyContent: "center",
                                  flexShrink: 0,
                                }}
                              >
                                <Application size={16} style={{ color: "white" }} />
                              </div>
                              <div style={{ minWidth: 0, flex: 1 }}>
                                <h4
                                  style={{
                                    margin: "0 0 0.125rem 0",
                                    fontSize: "0.875rem",
                                    fontWeight: 600,
                                    color: "var(--cds-text-primary)",
                                    overflow: "hidden",
                                    textOverflow: "ellipsis",
                                    whiteSpace: "nowrap",
                                  }}
                                >
                                  {skill.name}
                                </h4>
                              </div>
                            </div>
                            <Tag type="blue" size="sm" style={{ whiteSpace: "nowrap", flexShrink: 0 }}>
                              {skill.source}
                            </Tag>
                          </div>

                          {/* Content */}
                          <div style={{ padding: "1rem", display: "flex", flexDirection: "column", gap: "0.75rem" }}>
                            <p
                              style={{
                                margin: 0,
                                fontSize: "0.75rem",
                                color: "var(--cds-text-secondary)",
                                lineHeight: 1.6,
                              }}
                            >
                              {displayDesc || "No description available"}
                            </p>

                            {shouldTruncate && (
                              <Button
                                kind="ghost"
                                size="sm"
                                onClick={() => {
                                  setExpandedSkills((prev) => {
                                    const next = new Set(prev);
                                    if (isExpanded) {
                                      next.delete(skill.name);
                                    } else {
                                      next.add(skill.name);
                                    }
                                    return next;
                                  });
                                }}
                                style={{ justifyContent: "flex-start", paddingLeft: 0 }}
                              >
                                {isExpanded ? "Show less" : "Show more"}
                              </Button>
                            )}

                            {skill.requirements && skill.requirements.length > 0 && (
                              <div style={{ marginTop: "0.25rem" }}>
                                <div
                                  style={{
                                    fontSize: "0.7rem",
                                    fontWeight: 700,
                                    color: "var(--cds-text-primary)",
                                    textTransform: "uppercase",
                                    letterSpacing: "0.5px",
                                    marginBottom: "0.5rem",
                                  }}
                                >
                                  Requirements
                                </div>
                                <div style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem" }}>
                                  {skill.requirements.map((req) => (
                                    <Tag key={req} type="cool-gray" size="sm">
                                      {req}
                                    </Tag>
                                  ))}
                                </div>
                              </div>
                            )}
                          </div>
                        </Tile>
                      );
                    })}
                  </Stack>
                )}
                </div>
              )}
                </div>
              </Layer>
            </div>
                  )}
                </TabPanel>)}
              </TabPanels></div>
            </Tabs>
          </div>
        </aside>
      )}

      {activeView === "chat" && windowW < BP_HIDE_RIGHT && (leftOpen || rightOpen) && (
        <button className="chat-panel-scrim" aria-label="Close side panel" onClick={() => { setLeftOpen(false); setRightOpen(false); }} />
      )}

      <ComposedModal
        open={!!fileModal}
        onClose={() => setFileModal(null)}
        size="lg"
        isFullWidth
      >
        <ModalHeader
          title={fileModal?.name ?? ""}
          buttonOnClick={() => setFileModal(null)}
        />
        <ModalBody hasScrollingContent className="chat-landing-file-modal-body">
          {fileModal && (
            <div className="chat-landing-file-modal-markdown">
              <Markdown>
                {fileModal.name.toLowerCase().endsWith(".md")
                  ? fileModal.content
                  : `\`\`\`\n${fileModal.content}\n\`\`\``}
              </Markdown>
            </div>
          )}
        </ModalBody>
        {fileModal && (
          <ModalFooter className="chat-landing-file-modal-footer">
            <Button
              kind="secondary"
              renderIcon={Download}
              onClick={async () => {
                try {
                  const res = await api.getWorkspaceDownload(fileModal.path, effectiveChatThreadId || undefined, effectiveChatAgentId);
                  if (res.ok) {
                    const blob = await res.blob();
                    const url = URL.createObjectURL(blob);
                    const a = document.createElement("a");
                    a.href = url;
                    a.download = fileModal.name;
                    a.click();
                    URL.revokeObjectURL(url);
                  }
                } catch (err) {
                  addToast("error", "Download failed", err instanceof Error ? err.message : "Unknown error");
                }
              }}
            >
              Download
            </Button>
            <Button kind="primary" onClick={() => setFileModal(null)}>
              Close
            </Button>
          </ModalFooter>
        )}
      </ComposedModal>

      <ComposedModal
        open={!!knowledgePreviewModal}
        onClose={closeKnowledgePreviewModal}
        size="lg"
        isFullWidth
      >
        <ModalHeader
          title={knowledgePreviewModal?.attachment.display_name ?? ""}
          buttonOnClick={closeKnowledgePreviewModal}
        />
        <ModalBody hasScrollingContent className="chat-landing-file-modal-body">
          {knowledgePreviewModal && (
            knowledgePreviewModal.isPdf ? (
              <iframe
                title={knowledgePreviewModal.attachment.display_name}
                src={knowledgePreviewModal.downloadUrl}
                style={{ width: "100%", minHeight: "70vh", border: "none" }}
              />
            ) : (
              <div className="chat-landing-file-modal-markdown">
                <Markdown>
                  {knowledgePreviewModal.attachment.display_name.toLowerCase().endsWith(".md")
                    ? knowledgePreviewModal.content ?? ""
                    : `\`\`\`\n${knowledgePreviewModal.content ?? ""}\n\`\`\``}
                </Markdown>
              </div>
            )
          )}
        </ModalBody>
        {knowledgePreviewModal && (
          <ModalFooter className="chat-landing-file-modal-footer">
            <Button
              kind="secondary"
              renderIcon={Download}
              onClick={() => {
                const anchor = document.createElement("a");
                anchor.href = knowledgePreviewModal.downloadUrl;
                anchor.download = knowledgePreviewModal.attachment.display_name;
                anchor.click();
              }}
            >
              Download
            </Button>
            <Button kind="primary" onClick={closeKnowledgePreviewModal}>
              Close
            </Button>
          </ModalFooter>
        )}
      </ComposedModal>

      {/* Toast Notifications */}
      <div
        style={{
          position: "fixed",
          top: "3rem",
          right: "1rem",
          zIndex: 9999,
          display: "flex",
          flexDirection: "column",
          gap: "0.5rem",
          maxWidth: "400px",
        }}
      >
        {toastNotifications.map((toast) => (
          <ToastNotification
            key={toast.id}
            kind={toast.kind}
            title={toast.title}
            subtitle={toast.subtitle}
            timeout={5000}
            onClose={() => removeToast(toast.id)}
            lowContrast
          />
        ))}
      </div>
    </div>
  );
}
