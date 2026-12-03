/** Types for the personal API keys API (`/api/me/keys`, `/api/me/key-targets`). Values are never returned. */

export const PERSONAL_KEY_NAME_PATTERN = /^[A-Za-z0-9._-]{1,64}$/;
export const PERSONAL_KEY_MAX_VALUE_BYTES = 8192;
export const PERSONAL_KEY_MAX_DESCRIPTION_CHARS = 256;

/** A gateway server that a personal key can be bound to. */
export interface PersonalKeyTargetRef {
  gateway_instance_id: string;
  server: string;
}

export interface PersonalKey {
  id: string;
  name: string;
  description: string;
  created_at: string;
  updated_at: string;
  targets: PersonalKeyTargetRef[];
}

/** A server that needs a personal key, with this user's binding (`key_id` is null when unbound). */
export interface PersonalKeyTarget extends PersonalKeyTargetRef {
  gateway_host: string;
  credential: string;
  agents: string[];
  key_id: string | null;
}

export interface CreatePersonalKeyBody {
  name: string;
  value: string;
  description?: string;
  targets?: PersonalKeyTargetRef[];
}

export interface UpdatePersonalKeyBody {
  name?: string;
  value?: string;
  description?: string;
}

export interface BindPersonalKeyTargetBody extends PersonalKeyTargetRef {
  key_id: string;
}

/** Unbind a target; with `key_id`, only while the target is still bound to that key. */
export interface UnbindPersonalKeyTargetBody extends PersonalKeyTargetRef {
  key_id?: string;
}
