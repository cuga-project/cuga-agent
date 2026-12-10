import { AsyncButton, useModalClose } from "agentic_chat/LoadingState";
import React, { useState, useEffect, useRef, useId } from "react";
import {
  ComposedModal,
  ModalHeader,
  ModalBody,
  ModalFooter,
  Button,
  InlineNotification,
  InlineLoading,
  TextInput,
  TextArea,
  FormGroup,
  Select,
  SelectItem,
  ClickableTile,
  Checkbox,
} from "@carbon/react";
import { Template, Folder, Connect } from "@carbon/icons-react";
import type {
  ToolEntry,
  ToolAuth,
  AuthType,
  GatewayServer,
  GatewayRunAs,
  GatewayToolDef,
  GatewayToolServer,
  GatewayCredentialMode,
  GatewayServerCredential,
} from "./types/tools";
import { AUTH_TYPE_OPTIONS, parseGatewayInstanceUrl } from "./types/tools";
import * as api from "./api";
import { useAuth } from "./AuthContext";
import { matchSecretRef, secretIdFromRef, storedRefMissingFromList } from "./secretRefUtils";
import "./AddToolModal.css";

interface AddToolModalProps {
  onClose: () => void;
  onSave: (tool: ToolEntry) => void;
  initial?: ToolEntry | null;
  agentId?: string;
  /** Open as the dedicated MCP gateway form (no templates, type or connection choice). */
  gatewayOnly?: boolean;
  launcherButtonRef?: React.RefObject<HTMLButtonElement | null>;
}

const emptyAuth: ToolAuth = { type: "none" };

type McpConnectionMode = "url" | "url-http" | "command" | "gateway";

const GATEWAY_AUTH_TYPE: AuthType = "account_iam_apikey";
const SECRET_REF_PREFIXES = ["db://", "vault://", "aws://", "env://"];

/** A saved secret selected for a gateway: env secrets are listed by their bare name. */
function gatewaySecretRef(value: string): string {
  return SECRET_REF_PREFIXES.some((p) => value.startsWith(p)) ? value : `env://${value}`;
}

const CREDENTIAL_OPTIONS: { value: GatewayCredentialMode; text: string }[] = [
  { value: "gateway", text: "Gateway handles it" },
  { value: "personal", text: "Each user's personal key" },
  { value: "personal_or_shared", text: "Personal key, else agent secret" },
];

const HEADER_AUTHORIZATION = "Authorization";
const HEADER_X_API_KEY = "X-API-Key"; // pragma: allowlist secret

/** How the "Key is sent as" select shows a header setting. */
type HeaderChoice = "authorization_bearer" | "authorization_raw" | "x_api_key" | "custom";

const HEADER_CHOICE_OPTIONS: { value: HeaderChoice; text: string }[] = [
  { value: "authorization_bearer", text: "Authorization: Bearer <key>" },
  { value: "authorization_raw", text: "Authorization: <key>" },
  { value: "x_api_key", text: "X-API-Key: <key>" }, // pragma: allowlist secret
  { value: "custom", text: "Custom header" },
];

const HEADER_PASSTHROUGH_HELP =
  "The gateway sends this header only if it is in the server's Passthrough Headers in the gateway (X-API-Key is there by default).";
const HEADER_NAME_INVALID_TEXT = "Use letters, digits and - only; some headers are not allowed";

// Same rules as valid_header_name in the registry (mcp_gateway.py): letters, digits and "-",
// 1-64 characters, and not one of these names (compared in lower case).
const HEADER_NAME_PATTERN = /^[A-Za-z0-9-]{1,64}$/;
const BLOCKED_HEADER_NAMES = new Set([
  "cookie",
  "set-cookie",
  "host",
  "content-type",
  "content-length",
  "connection",
  "transfer-encoding",
  "te",
  "trailer",
  "upgrade",
  "keep-alive",
  "proxy-authorization",
  "proxy-connection",
  "x-upstream-authorization",
  "mcp-session-id",
  "x-mcp-session-id",
  "mcp-protocol-version",
  "x-context-forge-gateway-id",
  "accept",
]);

function isValidHeaderName(name: string): boolean {
  return HEADER_NAME_PATTERN.test(name) && !BLOCKED_HEADER_NAMES.has(name.toLowerCase());
}

/** The saved header name; a missing name means Authorization, a null or empty one stays empty (invalid). */
function headerNameOf(cred: GatewayServerCredential): string { // pragma: allowlist secret
  return cred.header_name === undefined ? HEADER_AUTHORIZATION : cred.header_name ?? "";
}

/** The select choice for a saved setting; any other header name is a custom one. */
function headerChoiceOf(cred: GatewayServerCredential): HeaderChoice { // pragma: allowlist secret
  const name = headerNameOf(cred);
  const format = cred.header_format ?? "bearer";
  if (name.toLowerCase() === HEADER_AUTHORIZATION.toLowerCase()) {
    return format === "raw" ? "authorization_raw" : "authorization_bearer";
  }
  if (name === HEADER_X_API_KEY && format === "raw") return "x_api_key";
  return "custom";
}

/** The `header_name` and `header_format` a select choice sets. */
function headerSettingFor(choice: HeaderChoice): Pick<GatewayServerCredential, "header_name" | "header_format"> {
  switch (choice) {
    case "authorization_bearer":
      return { header_name: HEADER_AUTHORIZATION, header_format: "bearer" };
    case "authorization_raw":
      return { header_name: HEADER_AUTHORIZATION, header_format: "raw" };
    case "x_api_key":
      return { header_name: HEADER_X_API_KEY, header_format: "raw" };
    default:
      return { header_name: HEADER_AUTHORIZATION, header_format: "bearer" };
  }
}

/** A server's credential settings as edited in the form (no default fields dropped). */
type ServerCredentialMap = Record<string, GatewayServerCredential>;

function credentialMapFrom(servers: GatewayServerCredential[] | undefined): ServerCredentialMap {
  const map: ServerCredentialMap = {};
  (servers ?? []).forEach((s) => {
    if (s && typeof s.name === "string" && s.name) map[s.name] = { ...s };
  });
  return map;
}

/** Identifies a gateway instance: the URL's origin and its instance ID ("" when not a gateway URL). */
function gatewayInstanceKey(url: string): string {
  const id = parseGatewayInstanceUrl(url);
  if (!id) return "";
  try {
    return `${new URL(url.trim()).origin}\u0000${id}`;
  } catch {
    return "";
  }
}

// Pre-configured tool templates
interface ToolTemplate {
  id: string;
  name: string;
  description: string;
  icon: React.ComponentType<any>;
  config: Partial<ToolEntry> & { mcpMode?: McpConnectionMode; argsText?: string };
}

const TOOL_TEMPLATES: ToolTemplate[] = [
  {
    id: "mcp_gateway",
    name: "MCP Gateway instance",
    description: "Connect workspace tools as a signed-in user or service ID",
    icon: Connect,
    config: {
      name: "",
      type: "mcp",
      mcpMode: "gateway",
      description: "Tools from the MCP gateway",
      transport: "http",
    },
  },
  {
    id: "filesystem",
    name: "Filesystem",
    description: "Read and write files in a specified directory",
    icon: Folder,
    config: {
      name: "filesystem",
      type: "mcp",
      mcpMode: "command",
      command: "npx",
      argsText: "-y\n@modelcontextprotocol/server-filesystem\n./cuga_workspace",
      description: "Filesystem access for reading and writing files",
      transport: "stdio",
    },
  },
  {
    id: "drawio",
    name: "Drawio",
    description: "Create and manipulate diagrams using Draw.io",
    icon: Template,
    config: {
      name: "drawio",
      type: "mcp",
      mcpMode: "command",
      command: "npx",
      argsText: "-y\n@next-ai-drawio/mcp-server@latest",
      description: "Drawio diagram creation and manipulation server",
      transport: "stdio",
    },
  },
  {
    id: "browser_mcp",
    name: "Browser_MCP",
    description: "Browser automation and web interaction capabilities",
    icon: Template,
    config: {
      name: "browser_mcp",
      type: "mcp",
      mcpMode: "command",
      command: "npx",
      argsText: "-y\n@agent-infra/mcp-server-browser@latest",
      description: "Browser automation and web interaction server",
      transport: "stdio",
    },
  },
];

function initFromTool(initial: ToolEntry | null | undefined) {
  const auth = initial?.auth ?? emptyAuth;
  const val = auth.value ?? "";
  const hasCmd = !!(initial?.command?.trim());
  const transport = initial?.transport ?? (initial?.url ? "sse" : "stdio");
  return {
    name: initial?.name ?? "",
    type: (initial?.type ?? "mcp") as "mcp" | "openapi",
    mcpMode: (initial?.gateway ? "gateway" : hasCmd ? "command" : transport === "http" ? "url-http" : "url") as McpConnectionMode,
    url: initial?.url ?? "",
    command: initial?.command ?? "",
    argsText: (initial?.args ?? []).join("\n"),
    description: initial?.description ?? "",
    authType: (!auth.type || auth.type === "none" ? "none" : auth.type) as AuthType,
    authKey: auth.key ?? "",
    authValue: val,
    useSavedSecret: typeof val === "string" && SECRET_REF_PREFIXES.some((p) => val.startsWith(p)),
  };
}

export function AddToolModal({ onClose, onSave, initial, agentId, gatewayOnly, launcherButtonRef }: AddToolModalProps) {
  const formId = useId();
  const modalElement = useRef<HTMLDivElement | null>(null);
  const fallbackLauncher = useRef<HTMLElement | null>(typeof document === "undefined" ? null : document.activeElement as HTMLElement);
  useEffect(() => () => {
    // Callers unmount this dialog on close, so Carbon never receives open=false.
    // Return focus after the modal is removed, including browsers that do not
    // focus pointer-activated buttons automatically.
    const launcher = launcherButtonRef?.current ?? fallbackLauncher.current;
    requestAnimationFrame(() => {
      if (!modalElement.current?.isConnected && launcher?.isConnected) launcher.focus();
    });
  }, [launcherButtonRef]);
  const init = initFromTool(initial);
  const gatewayForm = !!gatewayOnly || !!initial?.gateway;
  // Per-server credential choices are shown (and changed) only when personal keys are on.
  const { personalKeysEnabled } = useAuth();
  if (gatewayOnly && !initial) {
    init.mcpMode = "gateway";
    init.description = "Tools from the MCP gateway";
  }
  const [submitting, setSubmitting] = useState(false);
  const [creatingSecret, setCreatingSecret] = useState(false);
  const [secretError, setSecretError] = useState("");
  const [secretsLoading, setSecretsLoading] = useState(true);
  const [name, setName] = useState(init.name);
  const [type, setType] = useState<"mcp" | "openapi">(init.type);
  const [mcpMode, setMcpMode] = useState<McpConnectionMode>(init.mcpMode);
  const [url, setUrl] = useState(init.url);
  const [command, setCommand] = useState(init.command);
  const [argsText, setArgsText] = useState(init.argsText);
  const [description, setDescription] = useState(init.description);
  const [envText, setEnvText] = useState(
    Object.entries(initial?.env ?? {}).map(([k, v]) => `${k}=${v}`).join("\n")
  );
  const [authType, setAuthType] = useState<AuthType>(init.authType);
  const [authKey, setAuthKey] = useState(init.authKey);
  const [authValue, setAuthValue] = useState(init.authValue);
  const [useSavedSecret, setUseSavedSecret] = useState(init.useSavedSecret);
  const [saveAsNewSecret, setSaveAsNewSecret] = useState(false);
  const [saveAsNewSecretKey, setSaveAsNewSecretKey] = useState("");
  const [secretsList, setSecretsList] = useState<{ id: string; description?: string; ref: string }[]>([]);
  const [inlineCreateOpen, setInlineCreateOpen] = useState(false);
  const [inlineCreateValue, setInlineCreateValue] = useState("");
  const [inlineCreateKey, setInlineCreateKey] = useState("");
  const [showTemplates, setShowTemplates] = useState(!initial && !gatewayForm);
  // MCP gateway instance: the instance's servers and tools (after Connect) and the selection.
  const [gatewayServers, setGatewayServers] = useState<GatewayServer[] | null>(null);
  const [gatewaySelected, setGatewaySelected] = useState<Set<string>>(
    () => new Set(initial?.gateway ? initial.include ?? [] : [])
  );
  const [gatewayRunAs, setGatewayRunAs] = useState<GatewayRunAs>(initial?.gateway?.run_as ?? "user");
  const [serverKeyModes, setServerKeyModes] = useState<ServerCredentialMap>(
    () => credentialMapFrom(initial?.gateway?.servers)
  );
  // Servers where the admin picked "Custom header" (kept even when the typed name equals a preset).
  const [customHeaderServers, setCustomHeaderServers] = useState<Record<string, boolean>>({});
  const [gatewayConnecting, setGatewayConnecting] = useState(false);
  const [gatewayError, setGatewayError] = useState("");
  const [submitError, setSubmitError] = useState("");
  const busy = submitting || creatingSecret || gatewayConnecting;
  const closeModal = useModalClose(busy, onClose);
  // Any route through the form can change a connection (including switching
  // templates or connection modes). Never reuse tools discovered for another identity.
  const discoveryContext = JSON.stringify([type, mcpMode, url, gatewayRunAs, authValue, useSavedSecret]);
  const previousDiscoveryContext = useRef(discoveryContext);
  useEffect(() => {
    if (previousDiscoveryContext.current !== discoveryContext) {
      setGatewayServers(null);
      setGatewaySelected(new Set());
      setGatewayError("");
    }
    previousDiscoveryContext.current = discoveryContext;
  }, [discoveryContext]);

  // Per-server credential settings belong to one gateway instance. They are reset only when the
  // instance changes (back to the saved ones when returning to the edited entry's instance);
  // a change of key or run_as on the same instance keeps them.
  const savedInstanceKey = initial?.gateway ? gatewayInstanceKey(initial.gateway.instance_url) : "";
  const currentInstanceKey = gatewayInstanceKey(url);
  const sameInstanceAsSaved = !!savedInstanceKey && currentInstanceKey === savedInstanceKey;
  const previousInstanceKey = useRef(currentInstanceKey);
  useEffect(() => {
    if (previousInstanceKey.current === currentInstanceKey) return;
    previousInstanceKey.current = currentInstanceKey;
    setServerKeyModes(sameInstanceAsSaved ? credentialMapFrom(initial?.gateway?.servers) : {});
    setCustomHeaderServers({});
  }, [currentInstanceKey, sameInstanceAsSaved, initial]);

  useEffect(() => {
    setSecretsLoading(true);
    Promise.all([api.getSecrets(agentId), api.getSecretsConfig()])
      .then(async ([secretsRes, configRes]) => {
        let mode = "local";
        if (configRes.ok) {
          const cfg = await configRes.json();
          mode = cfg.mode || "local";
        }
        if (secretsRes.ok) {
          const data = await secretsRes.json();
          const raw: { id: string; description?: string; source?: string }[] = data.secrets || data.overrides || [];
          setSecretsList(raw.map((s) => ({
            id: s.id,
            description: s.description,
            ref: s.source === "vault" || mode === "vault"
              ? `vault://secret/${s.id}#value`
              : s.source === "env"
                ? s.id
                : `db://${s.id}`,
          })));
        }
      })
      .catch(() => {})
      .finally(() => setSecretsLoading(false));
  }, [agentId]);

  const applyTemplate = (template: ToolTemplate) => {
    if (busy) return;
    const config = template.config;
    setName(config.name || "");
    setType(config.type || "mcp");
    setMcpMode(config.mcpMode || "url");
    setUrl(config.url || "");
    setCommand(config.command || "");
    setArgsText(config.argsText || (config.args || []).join("\n"));
    setDescription(config.description || "");
    const auth = config.auth ?? emptyAuth;
    setAuthType(auth.type === "none" || !auth.type ? "none" : auth.type);
    setAuthKey(auth.key ?? "");
    setAuthValue(auth.value ?? "");
    setEnvText(Object.entries(config.env ?? {}).map(([k, v]) => `${k}=${v}`).join("\n"));
    setShowTemplates(false);
  };

  const isGateway = type === "mcp" && mcpMode === "gateway";
  const effectiveAuthType: AuthType = isGateway ? GATEWAY_AUTH_TYPE : authType;
  const authOption = AUTH_TYPE_OPTIONS.find((o) => o.value === authType);
  const needsKey = !isGateway && (authOption?.needsKey ?? false);
  const gatewayInstanceId = isGateway ? parseGatewayInstanceUrl(url) : null;
  const gatewayUserMode = isGateway && gatewayRunAs === "user";
  // As saved on the edited entry: full definitions (user mode) or only name and server (service ID mode).
  const initialTools: (GatewayToolDef | GatewayToolServer)[] = initial?.gateway?.tools ?? [];
  // Definitions of the selected tools: from the last Connect, else as saved on the edited user-mode entry.
  const selectedToolDefs: GatewayToolDef[] = (() => {
    const known = new Map<string, GatewayToolDef>();
    if (initial?.gateway?.run_as === "user") initialTools.forEach((t) => known.set(t.name, { description: "", ...t }));
    (gatewayServers ?? []).forEach((sv) => sv.tools.forEach((t) => known.set(t.name, { ...t, server: sv.name })));
    return [...gatewaySelected].sort().map((n) => known.get(n)).filter((t): t is GatewayToolDef => !!t);
  })();
  // The gateway server of each selected tool, from the last Connect, else as saved. A service ID
  // entry saves only this map: the registry sends a personal key only to the tool's saved server.
  const selectedToolServers: GatewayToolServer[] = (() => {
    const servers = new Map<string, string>();
    initialTools.forEach((t) => { if (t.server) servers.set(t.name, t.server); });
    (gatewayServers ?? []).forEach((sv) => sv.tools.forEach((t) => servers.set(t.name, sv.name)));
    return [...gatewaySelected].sort().flatMap((n) => {
      const server = servers.get(n);
      return server ? [{ name: n, server }] : [];
    });
  })();
  // The selected saved secret (by the "Use saved secret" choice, not by the value's form: an env
  // secret is a bare name), else the ref stored on the edited entry when nothing is entered.
  const gatewayKeyRef = (() => {
    const v = authValue.trim();
    if (v && useSavedSecret) return gatewaySecretRef(v);
    const prev = initial?.gateway ? initial.auth?.value ?? "" : "";
    return !v && SECRET_REF_PREFIXES.some((p) => prev.startsWith(p)) ? prev : "";
  })();
  // A key typed now; it is saved as a new secret before the entry is saved.
  const gatewayPlainKey = (() => {
    const v = authValue.trim();
    return v && !useSavedSecret ? v : "";
  })();

  const credentialOf = (server: string): GatewayServerCredential =>
    serverKeyModes[server] ?? { name: server, credential: "gateway" };
  const updateCredential = (server: string, patch: Partial<GatewayServerCredential>) =>
    setServerKeyModes((prev) => {
      const next: GatewayServerCredential = { ...(prev[server] ?? { name: server, credential: "gateway" }), ...patch, name: server };
      if (next.credential !== "personal_or_shared") delete next.shared_ref;
      return { ...prev, [server]: next };
    });
  // Servers of the saved entry, shown for editing before the next Connect.
  const savedServerNames = !sameInstanceAsSaved ? [] : [
    ...new Set([
      ...initialTools.map((t) => t.server).filter((n): n is string => !!n),
      ...(initial?.gateway?.servers ?? []).map((s) => s.name),
    ]),
  ].sort();
  // Servers whose credential control is on screen now (none while personal keys are off).
  const visibleServerNames = !isGateway || !personalKeysEnabled
    ? []
    : gatewayServers ? gatewayServers.map((sv) => sv.name) : savedServerNames;
  // The `servers` to save: every entry the admin changed or that was saved before (never dropped on edit).
  // Saved entries of the same instance that are not in the form state are kept as they were. While
  // personal keys are off the controls are hidden and the saved entries are kept unchanged.
  const savedServers = (): GatewayServerCredential[] => !personalKeysEnabled
    ? (sameInstanceAsSaved ? initial?.gateway?.servers ?? [] : [])
    : [
      ...Object.values(serverKeyModes),
      ...(sameInstanceAsSaved ? initial?.gateway?.servers ?? [] : []).filter((s) => !(s.name in serverKeyModes)),
    ]
      .filter((c) => c.credential !== "gateway" || initial?.gateway?.servers?.some((s) => s.name === c.name))
      .map((c) => ({
        name: c.name,
        credential: c.credential,
        ...(c.credential === "personal_or_shared" && c.shared_ref ? { shared_ref: c.shared_ref } : {}),
        header_format: c.header_format ?? "bearer",
        // A saved invalid name stays as it is (no key is sent); only a missing name means Authorization.
        header_name: c.header_name === undefined ? HEADER_AUTHORIZATION : c.header_name,
      }))
      .sort((a, b) => a.name.localeCompare(b.name));
  // Only servers on screen are checked: a hidden entry must not block Save without a visible reason.
  const sharedRefMissing = visibleServerNames.some((n) => {
    const c = serverKeyModes[n];
    return c?.credential === "personal_or_shared" && !c.shared_ref;
  });
  // A server that sends a personal key needs a valid header name.
  const headerNameInvalid = visibleServerNames.some((n) => {
    const c = serverKeyModes[n];
    return !!c && c.credential !== "gateway" && !isValidHeaderName(headerNameOf(c));
  });

  const connectGateway = async () => {
    if (busy) return;
    setGatewayError("");
    setGatewayConnecting(true);
    try {
      const res = await api.discoverGateway(
        url.trim(),
        gatewayUserMode
          ? { runAs: "user" }
          : gatewayPlainKey
            ? { apiKey: gatewayPlainKey } // pragma: allowlist secret
            : { apiKeyRef: gatewayKeyRef }, // pragma: allowlist secret
        agentId
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setGatewayError(typeof data.detail === "string" ? data.detail : `Connect failed (${res.status})`);
        return;
      }
      const servers: GatewayServer[] = data.servers ?? [];
      setGatewayServers(servers);
      // Keep only selected tools that still exist; new tools stay unselected.
      const known = new Set(servers.flatMap((sv) => sv.tools.map((t) => t.name)));
      setGatewaySelected((prev) => new Set([...prev].filter((n) => known.has(n))));
    } catch (err) {
      setGatewayError(err instanceof Error ? err.message : "Connect failed");
    } finally {
      setGatewayConnecting(false);
    }
  };

  const toggleGatewayTools = (names: string[], checked: boolean) => {
    setGatewaySelected((prev) => {
      const next = new Set(prev);
      names.forEach((n) => (checked ? next.add(n) : next.delete(n)));
      return next;
    });
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy || !valid) return;
    setSubmitting(true);
    setSecretError("");
    try {
      setSubmitError("");
      if (isGateway && gatewayUserMode) {
        // No API key: the selected tools' definitions are saved, and calls carry each user's token.
        onSave({
          name: name.trim(),
          type: "mcp",
          url: url.trim(),
          transport: "http",
          description: description.trim() || undefined,
          gateway: {
            instance_url: url.trim(),
            run_as: "user",
            tools: selectedToolDefs,
            ...(savedServers().length > 0 ? { servers: savedServers() } : {}),
          },
          include: [...gatewaySelected].sort(),
        });
        onClose();
        return;
      }
      if (isGateway) {
        // The API key is stored only as a secret; a typed key becomes a new secret first.
        let ref = gatewayKeyRef;
        if (gatewayPlainKey) {
          const baseSlug = saveAsNewSecretKey.trim()
            ? saveAsNewSecretKey.trim().toLowerCase().replace(/\s+/g, "-").replace(/[^a-z0-9-]/g, "-")
            : `${name.trim() || "gateway"}-apikey-${Date.now()}`.toLowerCase().replace(/[^a-z0-9-]/g, "-");
          try {
            const res = await api.createSecret(baseSlug, gatewayPlainKey, `MCP gateway API key for ${name.trim()}`, undefined, agentId);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const data = await res.json().catch(() => ({}));
            ref = data.ref || `db://${baseSlug}`;
          } catch (err) {
            setSubmitError(`The API key could not be saved as a secret (${err instanceof Error ? err.message : "error"}). Nothing was saved.`);
            return;
          }
        }
        onSave({
          name: name.trim(),
          type: "mcp",
          url: url.trim(),
          transport: "http",
          description: description.trim() || undefined,
          gateway: {
            instance_url: url.trim(),
            run_as: "service",
            // Tools are listed from the gateway; only each selected tool's server is saved.
            ...(selectedToolServers.length > 0 ? { tools: selectedToolServers } : {}),
            ...(savedServers().length > 0 ? { servers: savedServers() } : {}),
          },
          auth: { type: GATEWAY_AUTH_TYPE, value: ref },
          include: [...gatewaySelected].sort(),
        });
        onClose();
        return;
      }
      const isCommandMcp = type === "mcp" && mcpMode === "command";
      const args = argsText.split("\n").map((s) => s.trim()).filter(Boolean);
      const tool: ToolEntry = {
        name: name.trim(),
        type,
        url: isCommandMcp ? undefined : (url.trim() || undefined),
        description: description.trim() || undefined,
      };
      if (isCommandMcp) {
        tool.command = command.trim();
        tool.args = args.length ? args : undefined;
        tool.transport = "stdio";
        const envEntries = envText
          .split("\n")
          .map((l) => l.trim())
          .filter(Boolean)
          .map((l) => {
            const idx = l.indexOf("=");
            return idx > 0 ? [l.slice(0, idx).trim(), l.slice(idx + 1).trim()] : null;
          })
          .filter((e): e is [string, string] => e !== null && e[0].length > 0);
        if (envEntries.length > 0) {
          tool.env = Object.fromEntries(envEntries);
        }
      } else if (type === "mcp" && url.trim()) {
        tool.transport = mcpMode === "url-http" ? "http" : "sse";
      }
      if (authType !== "none") {
        let authValueFinal = authValue.trim();

        if (saveAsNewSecret && authValueFinal) {
          const baseSlug = saveAsNewSecretKey.trim()
            ? saveAsNewSecretKey.trim().toLowerCase().replace(/\s+/g, "-").replace(/[^a-z0-9-]/g, "-")
            : `${name.trim() || "tool"}-${effectiveAuthType}-${Date.now()}`.toLowerCase().replace(/[^a-z0-9-]/g, "-");
          const slug = baseSlug;
          try {
            const res = await api.createSecret(slug, authValueFinal, `Auth for ${name.trim() || "tool"}`, undefined, agentId);
            if (!res.ok) throw new Error(`Failed to save secret (${res.status})`);
            if (res.ok) {
              const data = await res.json();
              authValueFinal = data.ref || `db://${slug}`;
            }
          } catch (error) { throw error; }
        }

        if (authValueFinal) {
          tool.auth = {
            type: authType,
            ...(needsKey && authKey.trim() && { key: authKey.trim() }),
            value: authValueFinal,
          };
        } else if (initial?.auth && initial.auth.type !== "none") {
          tool.auth = {
            ...initial.auth,
            type: authType,
            ...(needsKey && authKey.trim() && { key: authKey.trim() }),
          };
        }
      }
      onSave(tool);
      onClose();
    } catch (error) {
      setSecretError(error instanceof Error ? error.message : "Failed to save secret");
    } finally { setSubmitting(false); }
  };

  const NAME_RE = /^[a-z][a-z0-9_]*$/;
  const nameError = name.trim() === ""
    ? "Name is required"
    : !NAME_RE.test(name.trim())
      ? "Use lowercase letters, digits, and underscores only (e.g. my_tool)"
      : "";

  const isCommandMcp = type === "mcp" && mcpMode === "command";

  // Validate env lines only in command/stdio mode (env UI is hidden otherwise)
  const envLines = isCommandMcp ? envText.split("\n").map((l) => l.trim()).filter(Boolean) : [];
  const badEnvLines = envLines.filter((l) => {
    const idx = l.indexOf("=");
    return idx <= 0 || l.slice(0, idx).trim().length === 0;
  });
  const envError = badEnvLines.length > 0
    ? `Invalid env line${badEnvLines.length > 1 ? "s" : ""}: ${badEnvLines.map((l) => `"${l}"`).join(", ")}. Use KEY=VALUE format.`
    : "";

  const gatewayValid =
    !!gatewayInstanceId &&
    gatewaySelected.size > 0 &&
    !sharedRefMissing &&
    !headerNameInvalid &&
    (gatewayUserMode ? selectedToolDefs.length === gatewaySelected.size : !!(gatewayPlainKey || gatewayKeyRef));
  const valid = !nameError && !envError && description.trim().length > 0 && (
    type === "openapi"
      ? url.trim().length > 0
      : isGateway
        ? gatewayValid
        : isCommandMcp
          ? command.trim().length > 0
          : url.trim().length > 0
  );

  const renderCredentialControl = (server: string) => {
    const cred = credentialOf(server);
    const matchedRef = matchSecretRef(cred.shared_ref ?? "", secretsList);
    // Env secrets are listed by their bare name (local mode). In vault mode every option is a vault://
    // ref, so a saved env:// ref that matches no option is shown as it is, marked "not in list".
    const bareEnv = matchedRef.startsWith("env://") ? matchedRef.slice("env://".length) : matchedRef;
    const sharedValue = secretsList.some((s) => s.ref === bareEnv) ? bareEnv : matchedRef;
    const headerChoice: HeaderChoice = customHeaderServers[server] ? "custom" : headerChoiceOf(cred);
    const orphan = !!cred.shared_ref && (
      storedRefMissingFromList(cred.shared_ref, secretsList, sharedValue)
      || !secretsList.some((s) => s.ref === sharedValue)
    );
    return (
      <div className="add-tool-gateway-credential">
        <Select
          id={`gw-credential-${server}`}
          size="sm"
          labelText="Credential"
          value={cred.credential}
          disabled={busy}
          onChange={(e) => updateCredential(server, { credential: e.target.value as GatewayCredentialMode })}
        >
          {CREDENTIAL_OPTIONS.map((o) => (
            <SelectItem key={o.value} value={o.value} text={o.text} />
          ))}
        </Select>
        {cred.credential === "personal_or_shared" && (
          <Select
            id={`gw-shared-${server}`}
            size="sm"
            labelText="Agent secret used when a user has no key"
            value={sharedValue}
            disabled={busy || secretsLoading}
            invalid={!cred.shared_ref}
            invalidText="Choose the agent secret to use when a user has no key"
            onChange={(e) => updateCredential(server, { shared_ref: e.target.value ? gatewaySecretRef(e.target.value) : "" })}
          >
            <SelectItem value="" text="Select a secret" />
            {orphan && cred.shared_ref && <SelectItem value={cred.shared_ref} text={`${secretIdFromRef(cred.shared_ref)} (not in list)`} />}
            {secretsList.map((s) => (
              <SelectItem key={s.id} value={s.ref} text={s.description ? `${s.id} — ${s.description}` : s.id} />
            ))}
          </Select>
        )}
        {cred.credential !== "gateway" && (
          <Select
            id={`gw-header-${server}`}
            size="sm"
            labelText="Key is sent as"
            value={headerChoice}
            disabled={busy}
            helperText={headerChoice === "x_api_key" ? HEADER_PASSTHROUGH_HELP : undefined}
            onChange={(e) => {
              const choice = e.target.value as HeaderChoice;
              const custom = choice === "custom";
              setCustomHeaderServers((prev) => ({ ...prev, [server]: custom }));
              // Going to Custom starts with an empty name (shown as invalid until the admin types one).
              updateCredential(server, custom
                ? { header_name: "", header_format: "raw" }
                : headerSettingFor(choice));
            }}
          >
            {HEADER_CHOICE_OPTIONS.map((o) => (
              <SelectItem key={o.value} value={o.value} text={o.text} />
            ))}
          </Select>
        )}
        {cred.credential !== "gateway" && headerChoice === "custom" && (
          <TextInput
            id={`gw-header-name-${server}`}
            size="sm"
            labelText="Header name"
            value={headerNameOf(cred)}
            disabled={busy}
            invalid={!isValidHeaderName(headerNameOf(cred))}
            invalidText={HEADER_NAME_INVALID_TEXT}
            helperText={HEADER_PASSTHROUGH_HELP}
            onChange={(e) => updateCredential(server, { header_name: e.target.value })}
          />
        )}
      </div>
    );
  };

  const secretFields = (
    <>
      <Checkbox
        id="tool-use-saved-secret"
        labelText="Use saved secret"
        disabled={secretsLoading}
        checked={useSavedSecret}
        onChange={(_e, { checked }) => {
          setUseSavedSecret(!!checked);
          setInlineCreateOpen(false);
        }}
      />
      {secretsLoading && <InlineLoading description="Loading saved secrets…" aria-live="polite" />}
      {useSavedSecret ? (
        <>
          <Select
            id="tool-auth-secret"
            labelText="Secret"
            value={authValue.startsWith("env://") ? authValue.slice("env://".length) : authValue}
            onChange={(e) => { setAuthValue(e.target.value); }}
          >
            <SelectItem value="" text="Select a secret" />
            {secretsList.map((s) => (
              <SelectItem
                key={s.id}
                value={s.ref}
                text={s.description ? `${s.id} — ${s.description}` : s.id}
              />
            ))}
          </Select>
          <Button
            kind="ghost"
            size="sm"
            style={{ marginTop: "0.5rem" }}
            onClick={() => setInlineCreateOpen((v) => !v)}
          >
            {inlineCreateOpen ? "Cancel" : "Create new secret"}
          </Button>
          {inlineCreateOpen && (
            <div style={{ display: "flex", flexDirection: "column", gap: "0.5rem", marginTop: "0.5rem" }}>
              <TextInput
                id="tool-inline-secret-key"
                type="text"
                labelText="Key name"
                value={inlineCreateKey}
                onChange={(e) => setInlineCreateKey(e.target.value)}
                placeholder="e.g. my-tool-api-key"
                helperText="Optional; leave empty to auto-generate"
              />
              <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", alignItems: "flex-end" }}>
                <TextInput
                  id="tool-inline-secret-value"
                  type="password"
                  labelText="New secret value"
                  value={inlineCreateValue}
                  onChange={(e) => setInlineCreateValue(e.target.value)}
                  placeholder="Secret value"
                  autoComplete="off"
                />
                <AsyncButton
                  busy={creatingSecret}
                  busyLabel="Saving secret…"
                  size="sm"
                  style={{ marginTop: "auto" }}
                  disabled={!inlineCreateValue.trim()}
                  onClick={async () => {
                    if (busy) return;
                    setCreatingSecret(true);
                    setSecretError("");
                    try {
                    const baseSlug = inlineCreateKey.trim()
                      ? inlineCreateKey.trim().toLowerCase().replace(/\s+/g, "-").replace(/[^a-z0-9-]/g, "-")
                      : `${name.trim() || "tool"}-${effectiveAuthType}-${Date.now()}`.toLowerCase().replace(/[^a-z0-9-]/g, "-");
                    const slug = baseSlug || `${name.trim() || "tool"}-${effectiveAuthType}-${Date.now()}`.toLowerCase().replace(/[^a-z0-9-]/g, "-");
                    const res = await api.createSecret(slug, inlineCreateValue.trim(), `Auth for ${name.trim() || "tool"}`, undefined, agentId);
                    if (!res.ok) throw new Error(`Failed to save secret (${res.status})`);
                    const created = await res.json();
                    if (res.ok) {
                      setAuthValue(created.ref || `db://${slug}`);
                      setInlineCreateOpen(false);
                      setInlineCreateKey("");
                      setInlineCreateValue("");
                      Promise.all([api.getSecrets(agentId), api.getSecretsConfig()])
                        .then(async ([secretsRes, configRes]) => {
                          let mode = "local";
                          if (configRes.ok) {
                            const cfg = await configRes.json();
                            mode = cfg.mode || "local";
                          }
                          if (secretsRes.ok) {
                            const data = await secretsRes.json();
                            const raw: { id: string; description?: string; source?: string }[] = data.secrets || data.overrides || [];
                            setSecretsList(raw.map((s) => ({
                              id: s.id,
                              description: s.description,
                              ref: s.source === "vault" || mode === "vault"
                                ? `vault://secret/${s.id}#value`
                                : s.source === "env"
                                  ? s.id
                                  : `db://${s.id}`,
                            })));
                          }
                        })
                        .catch(() => {});
                    }
                    } catch (error) {
                      setSecretError(error instanceof Error ? error.message : "Failed to save secret");
                    } finally {
                      setCreatingSecret(false);
                    }
                  }}
                >
                  Save
                </AsyncButton>
              </div>
            </div>
          )}
        </>
      ) : (
        <>
          <TextInput
            id="tool-auth-value"
            type="password"
            labelText="Secret / token / value"
            value={authValue}
            onChange={(e) => { setAuthValue(e.target.value); }}
            placeholder="Leave empty to keep existing"
            autoComplete="off"
          />
          {!isGateway && (
            <Checkbox
              id="tool-save-as-secret"
              labelText="Save as new secret"
              checked={saveAsNewSecret}
              onChange={(_e, { checked }) => setSaveAsNewSecret(!!checked)}
            />
          )}
          {(saveAsNewSecret || (isGateway && !!gatewayPlainKey)) && (
            <TextInput
              id="tool-save-as-secret-key"
              type="text"
              labelText="Key name"
              value={saveAsNewSecretKey}
              onChange={(e) => setSaveAsNewSecretKey(e.target.value)}
              placeholder="e.g. my-tool-api-key"
              helperText="Optional; leave empty to auto-generate"
            />
          )}
        </>
      )}
    </>
  );

  const modalTitle = gatewayForm ? (initial ? "Edit MCP Gateway" : "Add MCP Gateway") : initial ? "Edit tool" : "Add tool";

  return (
    <ComposedModal ref={modalElement} launcherButtonRef={launcherButtonRef} aria-label={modalTitle} open onClose={closeModal} size="lg" preventCloseOnClickOutside className="add-tool-modal">
      <ModalHeader
        title={modalTitle}
        buttonOnClick={closeModal}
      />
      <ModalBody hasScrollingContent className="add-tool-modal-body">
        <form id={formId} onSubmit={handleSubmit}>
          <fieldset className="cuga-loading-fieldset" disabled={busy}>
          {submitError && <InlineNotification kind="error" lowContrast hideCloseButton title="Not saved" subtitle={submitError} />}
          {secretError && <InlineNotification kind="error" title={secretError} lowContrast hideCloseButton />}
          {!initial && showTemplates && (
            <div style={{ marginBottom: "1.5rem" }}>
              <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", marginBottom: "1rem" }}>
                <Template size={20} />
                <h4 className="cds--type-heading-compact-01">Start from a template</h4>
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(280px, 1fr))", gap: "1rem" }}>
                {TOOL_TEMPLATES.map((template) => {
                  const IconComponent = template.icon;
                  return (
                    <ClickableTile
                      key={template.id}
                      role="button"
                      aria-label={template.name}
                      disabled={busy}
                      onClick={() => applyTemplate(template)}
                      style={{ padding: "1rem" }}
                    >
                      <div style={{ display: "flex", alignItems: "flex-start", gap: "0.75rem" }}>
                        <IconComponent size={24} style={{ flexShrink: 0, marginTop: "0.125rem" }} />
                        <div style={{ flex: 1, minWidth: 0 }}>
                          <div className="cds--type-body-compact-01 cds--type-semibold" style={{ marginBottom: "0.25rem" }}>
                            {template.name}
                          </div>
                          <div className="cds--type-helper-text-01" style={{ color: "var(--cds-text-secondary)" }}>
                            {template.description}
                          </div>
                        </div>
                      </div>
                    </ClickableTile>
                  );
                })}
              </div>
              <div style={{ marginTop: "1rem", paddingTop: "1rem", borderTop: "1px solid var(--cds-border-subtle-01)" }}>
                <Button
                  kind="ghost"
                  size="sm"
                  onClick={() => setShowTemplates(false)}
                >
                  Or configure manually
                </Button>
              </div>
            </div>
          )}
          {!initial && !showTemplates && !gatewayForm && (
            <div style={{ marginBottom: "1rem" }}>
              <Button
                kind="ghost"
                size="sm"
                renderIcon={Template}
                onClick={() => setShowTemplates(true)}
              >
                Browse templates
              </Button>
            </div>
          )}
          <FormGroup legendText="">
            <TextInput
              id="tool-name"
              labelText="Name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder={type === "mcp" ? "e.g. my_tool" : "e.g. crm_api"}
              invalid={name.trim() !== "" && !!nameError}
              invalidText={nameError}
              helperText={!nameError || name.trim() === "" ? "Lowercase letters, digits, underscores (e.g. my_tool)" : undefined}
            />
          </FormGroup>
          {!gatewayForm && (
          <FormGroup legendText="">
            <Select
              id="tool-type"
              labelText="Type"
              value={type}
              onChange={(e) => setType(e.target.value as "mcp" | "openapi")}
            >
              <SelectItem value="mcp" text="MCP server" />
              <SelectItem value="openapi" text="OpenAPI service" />
            </Select>
          </FormGroup>
          )}
          {type === "mcp" && !gatewayForm && (
            <FormGroup legendText="">
              <Select
                id="tool-mcp-mode"
                labelText="Connection"
                value={mcpMode}
                onChange={(e) => setMcpMode(e.target.value as McpConnectionMode)}
              >
                <SelectItem value="url" text="URL (SSE)" />
                <SelectItem value="url-http" text="URL (HTTP)" />
                <SelectItem value="command" text="Command (stdio)" />
                <SelectItem value="gateway" text="MCP Gateway instance" />
              </Select>
            </FormGroup>
          )}
          {isGateway ? (
            <FormGroup legendText="">
              <TextInput
                id="tool-gateway-url"
                labelText="Gateway instance URL"
                value={url}
                onChange={(e) => {
                  setUrl(e.target.value);
                }}
                placeholder="https://<gateway>/?instance=<instance id>"
                invalid={url.trim() !== "" && !gatewayInstanceId}
                invalidText="Copy the URL from the gateway instance page in your workspace; it ends with ?instance=<id>"
                helperText="From the gateway instance page in your workspace"
              />
            </FormGroup>
          ) : type === "mcp" && mcpMode === "command" ? (
            <>
              <FormGroup legendText="">
                <TextInput
                  id="tool-command"
                  labelText="Command"
                  value={command}
                  onChange={(e) => setCommand(e.target.value)}
                  placeholder="e.g. npx"
                />
              </FormGroup>
              <FormGroup legendText="">
                <TextArea
                  id="tool-args"
                  labelText="Args (one per line)"
                  value={argsText}
                  onChange={(e) => setArgsText(e.target.value)}
                  placeholder={"-y\n@modelcontextprotocol/server-filesystem\n./cuga_workspace"}
                  rows={4}
                  helperText="One argument per line (e.g. -y, package name, working directory)"
                />
              </FormGroup>
              <FormGroup legendText="">
                <TextArea
                  id="tool-env"
                  labelText="Environment variables (one per line)"
                  value={envText}
                  onChange={(e) => setEnvText(e.target.value)}
                  placeholder={"API_KEY=your_api_key\nBASE_URL=http://localhost:8000"}
                  rows={3}
                  invalid={!!envError}
                  invalidText={envError}
                  helperText={!envError ? "KEY=VALUE per line. Use ENV_VAR_NAME as value to reference process env (e.g. MY_KEY=MY_KEY)" : undefined}
                />
              </FormGroup>
            </>
          ) : (
            <FormGroup legendText="">
              <TextInput
                id="tool-url"
                labelText="URL"
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder={
                  type === "mcp"
                    ? mcpMode === "url-http"
                      ? "https://example.com/mcp"
                      : "http://localhost:8112/sse"
                    : "http://localhost:8007/openapi.json"
                }
                required={type === "openapi" || mcpMode === "url" || mcpMode === "url-http"}
                helperText={
                  type === "mcp"
                    ? mcpMode === "url-http"
                      ? "MCP server Streamable HTTP endpoint"
                      : "MCP server SSE endpoint (e.g. /sse)"
                    : "OpenAPI spec URL"
                }
              />
            </FormGroup>
          )}
          <FormGroup legendText="">
            <TextArea
              id="tool-description"
              labelText="Description"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Short description of what this tool provides"
              rows={2}
              required
            />
          </FormGroup>
          {isGateway ? (
            <FormGroup legendText="Gateway access">
              <Select
                id="tool-gateway-run-as"
                labelText="Tool calls run as"
                value={gatewayRunAs}
                onChange={(e) => {
                  setGatewayRunAs(e.target.value as GatewayRunAs);
                }}
                helperText={
                  gatewayRunAs === "user"
                    ? "Each tool call uses the signed-in user’s identity and role. Scheduled runs need a service ID."
                    : "The API key's service ID, for every user and for scheduled runs. The gateway sees one identity."
                }
              >
                <SelectItem value="user" text="Signed-in user" />
                <SelectItem value="service" text="Service ID (instance API key)" />
              </Select>
              {gatewayUserMode ? (
                <p className="cds--type-helper-text-01" style={{ margin: "0.75rem 0 0.5rem" }}>
                  Connect with your sign-in, then choose the tools this agent can use. No tools are selected automatically.
                </p>
              ) : (
                <>
                  <p className="cds--type-helper-text-01" style={{ margin: "0.75rem 0 0.5rem" }}>
                    An API key created on the instance page, stored as a secret. It lists the instance's tools and makes the tool calls.
                  </p>
                  {secretFields}
                </>
              )}
              <AsyncButton
                busy={gatewayConnecting}
                busyLabel={gatewayServers ? "Refreshing tools…" : "Connecting…"}
                kind="tertiary"
                size="sm"
                style={{ marginTop: "0.75rem" }}
                disabled={!gatewayInstanceId || (!gatewayUserMode && !(gatewayPlainKey || gatewayKeyRef)) || gatewayConnecting}
                onClick={connectGateway}
              >
                {gatewayServers ? "Refresh tools" : "Connect"}
              </AsyncButton>
              {gatewayError && (
                <InlineNotification kind="error" lowContrast hideCloseButton title="Connect failed" subtitle={gatewayError} />
              )}
              {gatewayServers && (
                <div className="add-tool-gateway-tools" aria-label="Gateway tools">
                  {gatewayServers.length > 0 && (
                    <h4 className="add-tool-gateway-summary cds--type-heading-compact-01">
                      {gatewayServers.length} {gatewayServers.length === 1 ? "server" : "servers"} found — choose the tools for each
                    </h4>
                  )}
                  <p className="add-tool-gateway-selection" role="status" aria-live="polite">
                    Select the tools this agent may use ({gatewaySelected.size} selected)
                  </p>
                  {gatewayServers.length === 0 && <p className="cds--type-helper-text-01">This instance has no tools yet.</p>}
                  {gatewayServers.map((sv) => {
                    const names = sv.tools.map((t) => t.name);
                    const all = names.every((n) => gatewaySelected.has(n));
                    return (
                      <div key={sv.name} className="add-tool-gateway-server" role="group" aria-label={sv.name}>
                        <Checkbox
                          id={`gw-server-${sv.name}`}
                          labelText={<><strong>{sv.name}</strong> <span className="add-tool-gateway-server-count">({names.length} {names.length === 1 ? "tool" : "tools"})</span></>}
                          checked={all && names.length > 0}
                          indeterminate={!all && names.some((n) => gatewaySelected.has(n))}
                          onChange={(_e, { checked }) => toggleGatewayTools(names, !!checked)}
                        />
                        {personalKeysEnabled && renderCredentialControl(sv.name)}
                        <div className="add-tool-gateway-server-tools">
                          {sv.tools.map((t) => (
                            <Checkbox
                              key={t.name}
                              id={`gw-tool-${t.name}`}
                              labelText={<><span className="add-tool-gateway-tool-name">{t.name}</span>{t.description && <span className="add-tool-gateway-tool-description">{t.description}</span>}</>}
                              checked={gatewaySelected.has(t.name)}
                              onChange={(_e, { checked }) => toggleGatewayTools([t.name], !!checked)}
                            />
                          ))}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
              {!gatewayServers && gatewaySelected.size > 0 && (
                <p className="cds--type-helper-text-01" style={{ marginTop: "0.5rem" }}>
                  {gatewaySelected.size} tools selected. Connect to change the selection.
                </p>
              )}
              {personalKeysEnabled && !gatewayServers && savedServerNames.length > 0 && (
                <div className="add-tool-gateway-tools" aria-label="Server credentials">
                  <p className="add-tool-gateway-selection">Server credentials</p>
                  {savedServerNames.map((n) => (
                    <div key={n} className="add-tool-gateway-server" role="group" aria-label={n}>
                      <strong>{n}</strong>
                      {renderCredentialControl(n)}
                    </div>
                  ))}
                </div>
              )}
            </FormGroup>
          ) : (
          <FormGroup legendText="Authentication">
            <Select
              id="tool-auth-type"
              labelText="Auth type"
              value={authType}
              onChange={(e) => setAuthType(e.target.value as AuthType)}
            >
              {AUTH_TYPE_OPTIONS.map((opt) => (
                <SelectItem key={opt.value} value={opt.value} text={opt.label} />
              ))}
            </Select>
            {needsKey && (
              <TextInput
                id="tool-auth-key"
                labelText="Header / query key"
                value={authKey}
                onChange={(e) => setAuthKey(e.target.value)}
                placeholder={authType === "header" ? "X-API-Key" : "api_key"}
              />
            )}
            {authType !== "none" && secretFields}
          </FormGroup>
          )}
          </fieldset>
        </form>
      </ModalBody>
        <ModalFooter>
          <Button kind="secondary" disabled={busy} onClick={closeModal}>
            Cancel
          </Button>
          <AsyncButton kind="primary" type="submit" form={formId} busy={submitting} busyLabel={isGateway ? "Saving gateway…" : "Saving tool…"} disabled={!valid || creatingSecret || gatewayConnecting}>
            {initial ? "Save" : gatewayForm ? "Add gateway" : "Add tool"}
          </AsyncButton>
        </ModalFooter>
    </ComposedModal>
  );
}
