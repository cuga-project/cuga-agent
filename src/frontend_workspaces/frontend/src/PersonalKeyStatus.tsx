import React, { useCallback, useEffect, useRef, useState } from "react";
import { Button, Dropdown, InlineLoading, InlineNotification } from "@carbon/react";
import * as api from "./api";
import { MyKeysModal } from "./MyKeysModal";
import type { PersonalKey, PersonalKeyTarget, PersonalKeyTargetRef } from "./types/personalKeys";
import "./PersonalKeyStatus.css";

const targetId = (t: PersonalKeyTargetRef) => `${t.gateway_instance_id}\u0000${t.server}`;

async function bindError(res: Response): Promise<string> {
  if (res.status === 404) return "Personal keys are not available, or this key no longer exists.";
  const data = await res.json().catch(() => null);
  if (data && typeof data.detail === "string" && data.detail) return data.detail;
  return `Could not save the key (${res.status})`;
}

/**
 * Tools tab section: for each gateway server of the current agent that needs a personal key,
 * shows the user's key, or lets the user choose or add one. `loadingFallback` is the skeleton
 * shown during the first load (the caller owns the shared LoadingState import).
 */
export function PersonalKeyStatus({ agentId, loadingFallback }: { agentId: string; loadingFallback: React.ReactNode }) {
  const [targets, setTargets] = useState<PersonalKeyTarget[]>([]);
  const [keys, setKeys] = useState<PersonalKey[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  // Row IDs whose key is being chosen: a missing key always, a bound key after "Change".
  const [choosing, setChoosing] = useState<Set<string>>(new Set());
  const [pending, setPending] = useState<Set<string>>(new Set());
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [addFor, setAddFor] = useState<PersonalKeyTargetRef | null>(null);
  const loadSeq = useRef(0);
  const agentRef = useRef(agentId);
  agentRef.current = agentId;

  const load = useCallback(async (initial: boolean) => {
    const seq = ++loadSeq.current;
    if (initial) setLoading(true);
    setLoadError(null);
    try {
      const [targetsRes, keysRes] = await Promise.all([api.getMyKeyTargets(), api.getMyKeys()]);
      if (seq !== loadSeq.current) return;
      if (!targetsRes.ok || !keysRes.ok) {
        setLoadError("Could not load your key status.");
        return;
      }
      const [targetData, keyData] = await Promise.all([targetsRes.json(), keysRes.json()]);
      if (seq !== loadSeq.current) return;
      setTargets(Array.isArray(targetData) ? targetData : []);
      setKeys(Array.isArray(keyData) ? keyData : []);
    } catch {
      if (seq === loadSeq.current) setLoadError("Could not load your key status.");
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  // A different agent has different servers: drop the old state and reject old results.
  useEffect(() => {
    setTargets([]);
    setChoosing(new Set());
    setPending(new Set());
    setRowErrors({});
    void load(true);
    return () => {
      loadSeq.current++;
    };
  }, [agentId, load]);

  const rows = targets.filter((t) => t.agents?.includes(agentId));

  const setIn = (setter: React.Dispatch<React.SetStateAction<Set<string>>>, id: string, on: boolean) =>
    setter((prev) => {
      const next = new Set(prev);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });

  const bind = async (target: PersonalKeyTarget, key: PersonalKey) => {
    const id = targetId(target);
    if (pending.has(id)) return;
    const forAgent = agentId;
    setIn(setPending, id, true);
    setRowErrors((prev) => ({ ...prev, [id]: "" }));
    try {
      const res = await api.bindMyKeyTarget({
        gateway_instance_id: target.gateway_instance_id,
        server: target.server,
        key_id: key.id,
      });
      if (forAgent !== agentRef.current) return;
      if (!res.ok) {
        const message = await bindError(res);
        if (forAgent === agentRef.current) setRowErrors((prev) => ({ ...prev, [id]: message }));
        // 404: the key was deleted (for example in My keys); reload so it leaves the list.
        if (res.status === 404 && forAgent === agentRef.current) void load(false);
        return;
      }
      setTargets((prev) => prev.map((t) => (targetId(t) === id ? { ...t, key_id: key.id } : t)));
      setIn(setChoosing, id, false);
    } catch {
      if (forAgent === agentRef.current) setRowErrors((prev) => ({ ...prev, [id]: "Could not save the key." }));
    } finally {
      if (forAgent === agentRef.current) setIn(setPending, id, false);
    }
  };

  if (loading) return <>{loadingFallback}</>;
  // A failed refresh keeps the rows the user already has and offers a retry above them.
  const loadErrorNotice = loadError ? (
    <div className="personal-key-status__load-error">
      <InlineNotification kind="error" lowContrast hideCloseButton title="Your keys" subtitle={loadError} />
      <Button kind="ghost" size="sm" onClick={() => void load(false)}>
        Retry
      </Button>
    </div>
  ) : null;
  if (loadError && rows.length === 0) return <div className="personal-key-status">{loadErrorNotice}</div>;
  if (rows.length === 0) return null;

  return (
    <section className="personal-key-status" aria-labelledby="personal-key-status-title">
      {loadErrorNotice}
      <h4 id="personal-key-status-title" className="personal-key-status__title">
        Your keys
      </h4>
      <ul className="personal-key-status__list">
        {rows.map((t) => {
          const id = targetId(t);
          const bound = keys.find((k) => k.id === t.key_id);
          const isChoosing = !bound || choosing.has(id);
          const busy = pending.has(id);
          const shared = t.credential === "personal_or_shared";
          return (
            <li key={id} className="personal-key-status__row">
              <div className="personal-key-status__line">
                <span className="personal-key-status__server">{t.server}</span>
                {bound ? (
                  <span className="personal-key-status__state personal-key-status__state--set">
                    <span aria-hidden="true">●</span> Your key: {bound.name}
                  </span>
                ) : (
                  <span className="personal-key-status__state personal-key-status__state--missing">
                    <span aria-hidden="true">○</span> {shared ? "Shared key in use" : "Needs your key"}
                  </span>
                )}
                {bound && !isChoosing && (
                  <Button
                    kind="ghost"
                    size="sm"
                    onClick={() => setIn(setChoosing, id, true)}
                    aria-label={`Change key for ${t.server}`}
                  >
                    Change
                  </Button>
                )}
              </div>
              {isChoosing && (
                <div className="personal-key-status__actions">
                  <Dropdown
                    id={`personal-key-choose-${id.replace(/\W/g, "_")}`}
                    size="sm"
                    titleText={`Choose key for ${t.server}`}
                    hideLabel
                    label={keys.length === 0 ? "No keys yet" : "Choose key"}
                    items={keys}
                    itemToString={(k: PersonalKey | null) => k?.name ?? ""}
                    selectedItem={null}
                    disabled={busy || keys.length === 0}
                    onChange={({ selectedItem }: { selectedItem: PersonalKey | null }) => {
                      if (selectedItem) void bind(t, selectedItem);
                    }}
                  />
                  <Button
                    kind="tertiary"
                    size="sm"
                    disabled={busy}
                    onClick={() => setAddFor({ gateway_instance_id: t.gateway_instance_id, server: t.server })}
                  >
                    Add new
                  </Button>
                  {bound && (
                    <Button kind="ghost" size="sm" disabled={busy} onClick={() => setIn(setChoosing, id, false)}>
                      Cancel
                    </Button>
                  )}
                  {busy && <InlineLoading description="Saving key…" aria-live="polite" />}
                </div>
              )}
              {rowErrors[id] && (
                <p className="personal-key-status__error" role="alert">
                  {rowErrors[id]}
                </p>
              )}
            </li>
          );
        })}
      </ul>
      {addFor && (
        <MyKeysModal
          open
          initialTarget={addFor}
          onClose={() => {
            // The row leaves "choose" mode; it shows the new key, or stays "Needs your key" if none was added.
            setChoosing((prev) => {
              const next = new Set(prev);
              next.delete(targetId(addFor));
              return next;
            });
            setAddFor(null);
            void load(false);
          }}
        />
      )}
    </section>
  );
}
