import { ContentSkeleton, AsyncButton, useModalClose } from "agentic_chat/LoadingState";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ComposedModal,
  ModalHeader,
  ModalBody,
  ModalFooter,
  Button,
  TextInput,
  Stack,
  MultiSelect,
  InlineNotification,
  DataTable,
  Table,
  TableHead,
  TableRow,
  TableHeader,
  TableBody,
  TableCell,
} from "@carbon/react";
import { Add, TrashCan, Edit } from "@carbon/icons-react";
import * as api from "./api";
import {
  PERSONAL_KEY_MAX_DESCRIPTION_CHARS,
  PERSONAL_KEY_MAX_VALUE_BYTES,
  PERSONAL_KEY_NAME_PATTERN,
  type PersonalKey,
  type PersonalKeyTarget,
  type PersonalKeyTargetRef,
} from "./types/personalKeys";

export interface MyKeysModalProps {
  open: boolean;
  onClose: () => void;
  /** Open the Add key form with this server already selected as a target. */
  initialTarget?: PersonalKeyTargetRef;
}

type FormState = { kind: "add" } | { kind: "edit"; key: PersonalKey };

interface TargetItem extends PersonalKeyTargetRef {
  id: string;
  label: string;
}

const FORM_ID = "my-keys-form";
const NAME_HELP = "1 to 64 characters: letters, digits, '.', '_' or '-'.";
const CONTROL_CHARS = /[\u0000-\u001f\u007f]/;

const targetId = (t: PersonalKeyTargetRef) => `${t.gateway_instance_id}\u0000${t.server}`;
const sameTarget = (a: PersonalKeyTargetRef, b: PersonalKeyTargetRef) => targetId(a) === targetId(b);
const targetLabel = (server: string, host: string) => `${server} · ${host}`;

function formatDate(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
}

/** The backend sends fixed messages as `detail` (never a stored or submitted value). */
async function errorMessage(res: Response, fallback: string): Promise<string> {
  if (res.status === 404) return "Personal keys are not available, or this key no longer exists.";
  const data = await res.json().catch(() => null);
  if (data && typeof data.detail === "string" && data.detail) return data.detail;
  return `${fallback} (${res.status})`;
}

export function MyKeysModal({ open, onClose, initialTarget }: MyKeysModalProps) {
  const [keys, setKeys] = useState<PersonalKey[]>([]);
  const [targets, setTargets] = useState<PersonalKeyTarget[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [targetsFailed, setTargetsFailed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [form, setForm] = useState<FormState | null>(null);
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const [description, setDescription] = useState("");
  const [selected, setSelected] = useState<PersonalKeyTargetRef[]>([]);
  const [nameTaken, setNameTaken] = useState(false);
  const [saving, setSaving] = useState(false);

  const [confirmDelete, setConfirmDelete] = useState<PersonalKey | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  const busy = saving || deleting;
  const closeModal = useModalClose(busy, onClose);
  const closeConfirm = useModalClose(deleting, () => { setConfirmDelete(null); setDeleteError(null); });

  // Results of an older request or of a closed dialog must not be applied.
  const loadSeq = useRef(0);
  const openRef = useRef(open);
  openRef.current = open;
  const initialTargetRef = useRef(initialTarget);
  initialTargetRef.current = initialTarget;

  const resetForm = useCallback(() => {
    setForm(null);
    setName("");
    setValue("");
    setDescription("");
    setSelected([]);
    setNameTaken(false);
  }, []);

  /** Reloads keys and targets. Returns the loaded keys, or null when the load failed or was superseded. */
  const load = useCallback(async (): Promise<PersonalKey[] | null> => {
    const seq = ++loadSeq.current;
    setLoadFailed(false);
    setTargetsFailed(false);
    try {
      const [keysRes, targetsRes] = await Promise.allSettled([api.getMyKeys(), api.getMyKeyTargets()]);
      if (seq !== loadSeq.current || !openRef.current) return null;
      if (keysRes.status !== "fulfilled" || !keysRes.value.ok) {
        const message = keysRes.status === "fulfilled"
          ? await errorMessage(keysRes.value, "Could not load your keys")
          : "Could not load your keys";
        if (seq !== loadSeq.current || !openRef.current) return null;
        setLoadFailed(true);
        setError(message);
        return null;
      }
      const keyData = await keysRes.value.json();
      let targetData: PersonalKeyTarget[] | null = null;
      if (targetsRes.status === "fulfilled" && targetsRes.value.ok) {
        targetData = await targetsRes.value.json();
      }
      if (seq !== loadSeq.current || !openRef.current) return null;
      const loadedKeys: PersonalKey[] = Array.isArray(keyData) ? keyData : [];
      setKeys(loadedKeys);
      if (targetData) setTargets(Array.isArray(targetData) ? targetData : []);
      setTargetsFailed(targetData === null);
      setError(null);
      return loadedKeys;
    } catch {
      if (seq !== loadSeq.current || !openRef.current) return null;
      setLoadFailed(true);
      setError("Could not load your keys");
      return null;
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) {
      loadSeq.current++;
      resetForm();
      setConfirmDelete(null);
      setDeleteError(null);
      setNotice(null);
      setError(null);
      setSaving(false);
      setDeleting(false);
      return;
    }
    setLoading(true);
    setKeys([]);
    setTargets([]);
    const initial = initialTargetRef.current;
    if (initial) {
      setForm({ kind: "add" });
      setSelected([{ gateway_instance_id: initial.gateway_instance_id, server: initial.server }]);
    }
    void load();
  }, [open, load, resetForm]);

  const keyName = useCallback(
    (id: string | null) => (id ? keys.find((k) => k.id === id)?.name ?? null : null),
    [keys],
  );

  const hostFor = useCallback(
    (t: PersonalKeyTargetRef) =>
      targets.find((x) => sameTarget(x, t))?.gateway_host ?? t.gateway_instance_id,
    [targets],
  );

  // Servers that need a personal key, plus any selected server that is no longer listed.
  const items: TargetItem[] = useMemo(() => {
    const editingId = form?.kind === "edit" ? form.key.id : null;
    const list: TargetItem[] = targets.map((t) => {
      const other = t.key_id && t.key_id !== editingId ? keyName(t.key_id) : null;
      const base = targetLabel(t.server, t.gateway_host);
      return {
        gateway_instance_id: t.gateway_instance_id,
        server: t.server,
        id: targetId(t),
        label: other ? `${base} (now uses key ${other})` : base,
      };
    });
    for (const s of selected) {
      if (!list.some((i) => i.id === targetId(s))) {
        list.push({ ...s, id: targetId(s), label: targetLabel(s.server, s.gateway_instance_id) });
      }
    }
    return list;
  }, [targets, selected, form, keyName]);

  const selectedItems = useMemo(
    () => items.filter((i) => selected.some((s) => sameTarget(s, i))),
    [items, selected],
  );

  const startAdd = () => {
    resetForm();
    setError(null);
    setNotice(null);
    setForm({ kind: "add" });
  };

  const startEdit = (key: PersonalKey) => {
    resetForm();
    setError(null);
    setNotice(null);
    setName(key.name);
    setDescription(key.description ?? "");
    setSelected(key.targets.map((t) => ({ gateway_instance_id: t.gateway_instance_id, server: t.server })));
    setForm({ kind: "edit", key });
  };

  const cancelForm = () => {
    resetForm();
    setError(null);
  };

  // --- validation (the backend enforces the same rules) -------------------------------------
  const isEdit = form?.kind === "edit";
  const trimmedValue = value.trim();
  const nameInvalid = name !== "" && !PERSONAL_KEY_NAME_PATTERN.test(name);
  const valueBytes = new TextEncoder().encode(trimmedValue).length;
  const valueError = valueBytes > PERSONAL_KEY_MAX_VALUE_BYTES
    ? `The value is longer than ${PERSONAL_KEY_MAX_VALUE_BYTES} bytes.`
    : CONTROL_CHARS.test(trimmedValue)
      ? "The value must not contain line breaks or control characters."
      : null;
  const descriptionError = description.length > PERSONAL_KEY_MAX_DESCRIPTION_CHARS
    ? `The description can have at most ${PERSONAL_KEY_MAX_DESCRIPTION_CHARS} characters.`
    : null;
  const valid =
    PERSONAL_KEY_NAME_PATTERN.test(name) &&
    valueError === null &&
    descriptionError === null &&
    (isEdit || trimmedValue !== "");

  const handleSave = async (event?: React.FormEvent) => {
    event?.preventDefault();
    if (!form || !valid || saving) return;
    setSaving(true);
    setError(null);
    setNameTaken(false);
    try {
      if (form.kind === "add") {
        const res = await api.createMyKey({
          name,
          value: trimmedValue,
          description,
          targets: selected,
        });
        if (!res.ok) {
          if (res.status === 409) setNameTaken(true);
          else setError(await errorMessage(res, "Could not save the key"));
          return;
        }
        resetForm();
        setNotice(`Key "${name}" saved.`);
      } else {
        const original = form.key;
        const patch: { name?: string; description?: string; value?: string } = {};
        if (name !== original.name) patch.name = name;
        if (description !== (original.description ?? "")) patch.description = description;
        if (trimmedValue) patch.value = trimmedValue;
        if (Object.keys(patch).length > 0) {
          const res = await api.updateMyKey(original.id, patch);
          if (!res.ok) {
            if (res.status === 409) setNameTaken(true);
            else setError(await errorMessage(res, "Could not save the key"));
            return;
          }
        }
        // The key changed already; later failures keep the form open with the new base state.
        const toUnbind = original.targets.filter((o) => !selected.some((s) => sameTarget(s, o)));
        const toBind = selected.filter((s) => !original.targets.some((o) => sameTarget(s, o)));
        let failure: string | null = null;
        for (const t of toUnbind) {
          // With key_id: a server rebound to another key in the meantime keeps that binding.
          const res = await api.unbindMyKeyTarget({
            gateway_instance_id: t.gateway_instance_id,
            server: t.server,
            key_id: original.id,
          });
          if (!res.ok) { failure = await errorMessage(res, "Could not remove a server"); break; }
        }
        if (!failure) {
          for (const t of toBind) {
            const res = await api.bindMyKeyTarget({
              gateway_instance_id: t.gateway_instance_id,
              server: t.server,
              key_id: original.id,
            });
            if (!res.ok) { failure = await errorMessage(res, "Could not add a server"); break; }
          }
        }
        if (failure) {
          setValue("");
          const fresh = await load();
          // load() clears the error on success, so set it after the reload. A retry then
          // diffs against the current state of the key.
          const reloaded = fresh?.find((k) => k.id === original.id);
          if (reloaded) setForm({ kind: "edit", key: reloaded });
          setError(`The key was saved, but its servers were not all updated. ${failure}`);
          return;
        }
        resetForm();
        setNotice(`Key "${name}" saved.`);
      }
      await load();
    } catch {
      setError("Could not save the key. Check your connection and try again.");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!confirmDelete || deleting) return;
    const key = confirmDelete;
    setDeleting(true);
    setDeleteError(null);
    try {
      const res = await api.deleteMyKey(key.id);
      if (!res.ok) {
        setDeleteError(await errorMessage(res, "Could not delete the key"));
        return;
      }
      setConfirmDelete(null);
      setNotice(`Key "${key.name}" deleted.`);
      await load();
    } catch {
      setDeleteError("Could not delete the key. Check your connection and try again.");
    } finally {
      setDeleting(false);
    }
  };

  // --- list view ------------------------------------------------------------------------------
  const headers = [
    { key: "name", header: "Name" },
    { key: "used", header: "Used for" },
    { key: "updated", header: "Updated" },
    { key: "actions", header: "Actions" },
  ];
  const rows = keys.map((k) => ({ id: k.id, name: k.name, used: "", updated: "", actions: "" }));

  const renderList = () => {
    if (loading) return <ContentSkeleton label="Loading your keys…" kind="table" rows={3} />;
    if (loadFailed && keys.length === 0) {
      return <Button kind="tertiary" onClick={() => { setLoading(true); setError(null); void load(); }}>Retry</Button>;
    }
    return (
      <>
        {loadFailed && (
          <Button kind="ghost" size="sm" onClick={() => void load()}>Retry refresh</Button>
        )}
        <p className="cds--type-helper-text-01" style={{ marginBottom: "1rem", color: "var(--cds-text-secondary)" }}>
          Personal keys are stored in Vault and used only for your own requests. A saved value is never shown again.
        </p>
        {keys.length === 0 ? (
          <p className="cds--type-body-compact-01" style={{ color: "var(--cds-text-secondary)" }}>
            You have no keys yet. Add a key to use it with a server that needs your own credential.
          </p>
        ) : (
          <DataTable rows={rows} headers={headers}>
            {({ rows: tableRows, headers: tableHeaders, getTableProps, getHeaderProps, getRowProps }: any) => (
              <Table {...getTableProps()} aria-label="My keys">
                <TableHead>
                  <TableRow>
                    {tableHeaders.map((h: any) => {
                      const { key, ...headerProps } = getHeaderProps({ header: h });
                      return <TableHeader key={key} {...headerProps}>{h.header}</TableHeader>;
                    })}
                  </TableRow>
                </TableHead>
                <TableBody>
                  {tableRows.map((row: any) => {
                    const k = keys.find((x) => x.id === row.id);
                    if (!k) return null;
                    const { key: rowKey, ...rowProps } = getRowProps({ row });
                    return (
                      <TableRow key={rowKey} {...rowProps}>
                        <TableCell>
                          <span style={{ fontWeight: 600, fontFamily: "monospace", overflowWrap: "anywhere" }}>{k.name}</span>
                          {k.description && (
                            <div className="cds--type-helper-text-01" style={{ color: "var(--cds-text-secondary)", overflowWrap: "anywhere" }}>
                              {k.description}
                            </div>
                          )}
                        </TableCell>
                        <TableCell>
                          {k.targets.length === 0 ? (
                            <span style={{ color: "var(--cds-text-secondary)" }}>Not used yet</span>
                          ) : (
                            k.targets.map((t) => (
                              <div key={targetId(t)} style={{ overflowWrap: "anywhere" }}>
                                {targetLabel(t.server, hostFor(t))}
                              </div>
                            ))
                          )}
                        </TableCell>
                        <TableCell>{formatDate(k.updated_at)}</TableCell>
                        <TableCell>
                          <div style={{ display: "flex", flexWrap: "wrap" }}>
                            <Button kind="ghost" size="sm" hasIconOnly renderIcon={Edit}
                              iconDescription={`Edit key ${k.name}`} disabled={busy}
                              onClick={() => startEdit(k)} />
                            <Button kind="ghost" size="sm" hasIconOnly renderIcon={TrashCan}
                              iconDescription={`Delete key ${k.name}`} disabled={busy}
                              onClick={() => { setDeleteError(null); setConfirmDelete(k); }} />
                          </div>
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            )}
          </DataTable>
        )}
      </>
    );
  };

  // --- form view ------------------------------------------------------------------------------
  const renderForm = () => (
    <form id={FORM_ID} onSubmit={handleSave} noValidate>
      <Stack gap={5}>
        <TextInput
          id="my-keys-name"
          labelText="Name"
          helperText={NAME_HELP}
          value={name}
          onChange={(e) => { setName(e.target.value); setNameTaken(false); }}
          invalid={nameInvalid || nameTaken}
          invalidText={nameTaken ? "You already have a key with this name." : NAME_HELP}
          autoComplete="off"
          disabled={saving}
          data-modal-primary-focus
        />
        <TextInput
          id="my-keys-value"
          type="password"
          labelText={isEdit ? "New value (optional)" : "Value"}
          helperText={isEdit
            ? "Leave empty to keep the stored value. The stored value is never shown."
            : "Stored in Vault. It is never shown again."}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          invalid={valueError !== null}
          invalidText={valueError ?? ""}
          autoComplete="new-password"
          disabled={saving}
        />
        <TextInput
          id="my-keys-description"
          labelText="Description (optional)"
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          invalid={descriptionError !== null}
          invalidText={descriptionError ?? ""}
          autoComplete="off"
          disabled={saving}
        />
        {targetsFailed ? (
          <InlineNotification kind="warning" title="Servers not loaded" lowContrast hideCloseButton
            subtitle="The list of servers that need a personal key could not be loaded. You can still save the key and choose servers later." />
        ) : items.length === 0 ? (
          <p className="cds--type-helper-text-01" style={{ color: "var(--cds-text-secondary)" }}>
            No server needs a personal key yet. You can save the key now and choose servers later.
          </p>
        ) : (
          <MultiSelect
            id="my-keys-targets"
            titleText="Use for these servers (optional)"
            helperText={`${selectedItems.length} selected. Server · gateway host`}
            label="Choose servers"
            autoAlign
            items={items}
            itemToString={(item: TargetItem | null) => item?.label ?? ""}
            selectedItems={selectedItems}
            onChange={({ selectedItems: next }: { selectedItems: TargetItem[] }) =>
              setSelected(next.map((i) => ({ gateway_instance_id: i.gateway_instance_id, server: i.server })))}
            disabled={saving}
          />
        )}
      </Stack>
    </form>
  );

  const title = form ? (isEdit ? "Edit key" : "Add key") : "My keys";

  return (
    <>
      <ComposedModal
        aria-label={title}
        open={open && confirmDelete === null}
        onClose={closeModal}
        size="lg"
        preventCloseOnClickOutside={form !== null}
      >
        <ModalHeader title={title} buttonOnClick={closeModal} />
        <ModalBody hasScrollingContent>
          {error && (
            <InlineNotification kind="error" title="Error" subtitle={error} lowContrast
              style={{ marginBottom: "1rem" }} onCloseButtonClick={() => setError(null)} />
          )}
          {notice && !form && (
            <InlineNotification kind="success" title="Done" subtitle={notice} lowContrast role="status"
              style={{ marginBottom: "1rem" }} onCloseButtonClick={() => setNotice(null)} />
          )}
          {form ? renderForm() : renderList()}
        </ModalBody>
        <ModalFooter>
          {form ? (
            <>
              <Button kind="secondary" disabled={saving} onClick={cancelForm}>Cancel</Button>
              <AsyncButton kind="primary" type="submit" form={FORM_ID} busy={saving}
                busyLabel="Saving key…" disabled={!valid}>
                {isEdit ? "Save" : "Add key"}
              </AsyncButton>
            </>
          ) : (
            <>
              <Button kind="secondary" onClick={closeModal}>Close</Button>
              <Button kind="primary" renderIcon={Add} onClick={startAdd}
                disabled={loading || (loadFailed && keys.length === 0)}>
                Add key
              </Button>
            </>
          )}
        </ModalFooter>
      </ComposedModal>

      <ComposedModal
        aria-label="Delete key"
        open={open && confirmDelete !== null}
        onClose={closeConfirm}
        size="sm"
        preventCloseOnClickOutside
      >
        <ModalHeader title="Delete key" buttonOnClick={closeConfirm} />
        <ModalBody>
          {deleteError && (
            <InlineNotification kind="error" title="Error" subtitle={deleteError} lowContrast hideCloseButton
              style={{ marginBottom: "1rem" }} />
          )}
          <p>
            Delete the key "{confirmDelete?.name}"? Its value is removed from Vault and it stops being used for{" "}
            {confirmDelete && confirmDelete.targets.length > 0
              ? `${confirmDelete.targets.length} ${confirmDelete.targets.length === 1 ? "server" : "servers"}`
              : "any server"}
            . This cannot be undone.
          </p>
        </ModalBody>
        <ModalFooter>
          <Button kind="secondary" disabled={deleting} onClick={closeConfirm}>Cancel</Button>
          <AsyncButton kind="danger" busy={deleting} busyLabel="Deleting key…" onClick={() => void handleDelete()}>
            Delete key
          </AsyncButton>
        </ModalFooter>
      </ComposedModal>
    </>
  );
}
