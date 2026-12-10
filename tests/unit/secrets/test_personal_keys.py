from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from cuga.backend.secrets import personal_keys
from cuga.backend.server.auth.models import UserInfo

pytestmark = pytest.mark.unit


def _sec(**overrides):
    values = {
        "mode": "vault",
        "personal_keys_enabled": True,
        "personal_keys_vault_base": "",
        "personal_keys_cache_seconds": 60,
        "personal_keys_owner_claim": "sub",
        "vault_secret_path": "c1/t1/i1",
        "vault_mount": "secret",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def sec(monkeypatch):
    holder = {"value": _sec()}
    monkeypatch.setattr(personal_keys, "_sec", lambda: holder["value"])

    def set_sec(**overrides):
        holder["value"] = _sec(**overrides)

    return set_sec


def test_user_segment_is_hash_not_raw():
    seg = personal_keys.user_segment("alice@x")
    assert seg.startswith("u_")
    assert len(seg) == 34
    assert "alice" not in seg
    assert seg == personal_keys.user_segment("alice@x")
    assert seg != personal_keys.user_segment("bob@x")


def test_tenant_base_drops_instance(sec):
    sec(vault_secret_path="c1/t1/i1", personal_keys_vault_base="")
    assert personal_keys.tenant_base() == "c1/t1"
    sec(vault_secret_path="c1/t1/i1", personal_keys_vault_base="x/y")
    assert personal_keys.tenant_base() == "x/y"
    sec(vault_secret_path="single", personal_keys_vault_base="")
    assert personal_keys.tenant_base() is None
    sec(vault_secret_path="", personal_keys_vault_base="")
    assert personal_keys.tenant_base() is None


def test_tenant_base_strips_mount_prefix(sec):
    sec(vault_secret_path="secret/c1/t1/i1", vault_mount="secret")
    assert personal_keys.tenant_base() == "c1/t1"


def test_vault_key_path_rejects_non_uuid(sec):
    with pytest.raises(ValueError):
        personal_keys.vault_key_path("a", "../b")
    with pytest.raises(ValueError):
        personal_keys.vault_key_path("a", "")
    key_id = str(uuid.uuid4())
    seg = personal_keys.user_segment("a")
    assert personal_keys.vault_key_path("a", key_id) == f"c1/t1/users/{seg}/keys/{key_id}"


def test_vault_key_path_requires_base(sec):
    sec(vault_secret_path="single")
    with pytest.raises(ValueError):
        personal_keys.vault_key_path("a", str(uuid.uuid4()))


def test_owner_id_uses_configured_claim(sec):
    user = UserInfo(sub="sub-1", raw_claims={"iam_id": "IBMid-9", "empty": ""})
    sec(personal_keys_owner_claim="sub")
    assert personal_keys.owner_id(user) == "sub-1"
    sec(personal_keys_owner_claim="iam_id")
    assert personal_keys.owner_id(user) == "IBMid-9"
    sec(personal_keys_owner_claim="missing")
    assert personal_keys.owner_id(user) is None
    sec(personal_keys_owner_claim="empty")
    assert personal_keys.owner_id(user) is None
    assert personal_keys.owner_id(None) is None
    sec(personal_keys_owner_claim="sub")
    assert personal_keys.owner_id(UserInfo(sub="x")) == "x"  # claim "sub" needs no raw_claims
    sec(personal_keys_owner_claim="iam_id")
    assert personal_keys.owner_id(UserInfo(sub="x")) is None


def test_enabled_requires_flag_and_vault_mode(sec):
    sec(personal_keys_enabled=True, mode="vault")
    assert personal_keys.enabled() is True
    sec(personal_keys_enabled=False, mode="vault")
    assert personal_keys.enabled() is False
    sec(personal_keys_enabled=True, mode="local")
    assert personal_keys.enabled() is False


@pytest.mark.parametrize(
    "flag,expected",
    [
        ("False", False),
        ("false", False),
        ("no", False),
        ("0", False),
        ("", False),
        ("off", False),
        (None, False),
        (0, False),
        (False, False),
        (True, True),
        ("true", True),
        ("TRUE", True),
        (" yes ", True),
        ("On", True),
        ("1", True),
        (1, True),
    ],
)
def test_enabled_parses_text_flags(sec, flag, expected):
    # Dynaconf can leave an environment value such as "False" as text; bool("False") is True.
    sec(personal_keys_enabled=flag, mode="vault")
    assert personal_keys.enabled() is expected


class FakeHvac:
    def __init__(self):
        self.calls = []
        self.store = {}
        self.kv = SimpleNamespace(v2=self)
        self.secrets = SimpleNamespace(kv=self.kv)

    def create_or_update_secret(self, path, secret, mount_point):
        self.calls.append(("write", path, mount_point))
        self.store[path] = secret

    def read_secret_version(self, path, mount_point, raise_on_deleted_version=True):
        self.calls.append(("read", path, mount_point))
        if path not in self.store:
            import hvac

            raise hvac.exceptions.InvalidPath()
        return {"data": {"data": self.store[path]}}

    def delete_metadata_and_all_versions(self, path, mount_point):
        self.calls.append(("delete", path, mount_point))
        self.store.pop(path, None)


@pytest.fixture
def vault(monkeypatch, sec):
    fake = FakeHvac()
    monkeypatch.setattr(personal_keys, "_client", None)
    monkeypatch.setattr(personal_keys, "_new_client", lambda: fake)
    monkeypatch.setattr(personal_keys, "_cache", {})
    return fake


def test_vault_write_read_delete_paths(vault):
    kv = personal_keys.PersonalKeyVault()
    key_id = str(uuid.uuid4())
    path = personal_keys.vault_key_path("alice", key_id)

    kv.write("alice", key_id, "s3cret-value")
    assert vault.calls[-1] == ("write", path, "secret")
    assert vault.store[path] == {"value": "s3cret-value"}

    assert kv.read("alice", key_id) == "s3cret-value"
    assert kv.read("alice", key_id) == "s3cret-value"
    assert [c[0] for c in vault.calls].count("read") == 1  # second read served from cache

    kv.delete("alice", key_id)
    assert vault.calls[-1] == ("delete", path, "secret")
    # delete cleared the cache, so the next read goes to Vault and finds nothing
    assert kv.read("alice", key_id) is None
    assert [c[0] for c in vault.calls].count("read") == 2


def test_delete_of_a_missing_path_succeeds(vault):
    import hvac

    def missing(path, mount_point):
        raise hvac.exceptions.InvalidPath()

    vault.delete_metadata_and_all_versions = missing
    personal_keys.PersonalKeyVault().delete("alice", str(uuid.uuid4()))  # must not raise


def test_read_cache_expires(vault, monkeypatch, sec):
    sec(personal_keys_cache_seconds=60)
    now = {"t": 1000.0}
    monkeypatch.setattr(personal_keys.time, "monotonic", lambda: now["t"])
    kv = personal_keys.PersonalKeyVault()
    key_id = str(uuid.uuid4())
    kv.write("alice", key_id, "v1")
    kv.read("alice", key_id)
    now["t"] += 61
    kv.read("alice", key_id)
    assert [c[0] for c in vault.calls].count("read") == 2


def test_write_clears_cached_value(vault):
    kv = personal_keys.PersonalKeyVault()
    key_id = str(uuid.uuid4())
    kv.write("alice", key_id, "v1")
    assert kv.read("alice", key_id) == "v1"
    kv.write("alice", key_id, "v2")
    assert kv.read("alice", key_id) == "v2"


def test_cache_is_per_owner_and_key(vault):
    kv = personal_keys.PersonalKeyVault()
    key_id = str(uuid.uuid4())
    kv.write("alice", key_id, "a")
    kv.write("bob", key_id, "b")
    assert kv.read("alice", key_id) == "a"
    assert kv.read("bob", key_id) == "b"


def test_forbidden_rebuilds_client_once(monkeypatch, sec):
    import hvac

    key_id = str(uuid.uuid4())

    class Expired(FakeHvac):
        def read_secret_version(self, path, mount_point, raise_on_deleted_version=True):
            raise hvac.exceptions.Forbidden()

    good = FakeHvac()
    good.store[personal_keys.vault_key_path("alice", key_id)] = {"value": "ok"}
    clients = [Expired(), good]
    built = []

    def new_client():
        built.append(1)
        return clients[len(built) - 1]

    monkeypatch.setattr(personal_keys, "_client", None)
    monkeypatch.setattr(personal_keys, "_new_client", new_client)
    monkeypatch.setattr(personal_keys, "_cache", {})

    assert personal_keys.PersonalKeyVault().read("alice", key_id) == "ok"
    assert len(built) == 2

    # Forbidden again after the rebuild is not retried a second time
    class AlwaysForbidden(FakeHvac):
        def read_secret_version(self, path, mount_point, raise_on_deleted_version=True):
            raise hvac.exceptions.Forbidden()

    always = [AlwaysForbidden(), AlwaysForbidden()]
    built.clear()
    monkeypatch.setattr(personal_keys, "_client", None)
    monkeypatch.setattr(personal_keys, "_cache", {})
    monkeypatch.setattr(personal_keys, "_new_client", lambda: (built.append(1), always[len(built) - 1])[1])
    with pytest.raises(hvac.exceptions.Forbidden):
        personal_keys.PersonalKeyVault().read("alice", key_id)
    assert len(built) == 2


def test_no_client_raises(monkeypatch, sec):
    monkeypatch.setattr(personal_keys, "_client", None)
    monkeypatch.setattr(personal_keys, "_new_client", lambda: None)
    with pytest.raises(RuntimeError):
        personal_keys.PersonalKeyVault().write("alice", str(uuid.uuid4()), "v")


def test_disabled_on_kv_v1_mount(sec):
    assert personal_keys.enabled() is True
    sec(vault_kv_version="2")
    assert personal_keys.enabled() is True
    sec(vault_kv_version="1")
    assert personal_keys.enabled() is False


def test_read_started_before_delete_does_not_cache_the_old_value(vault, monkeypatch):
    monkeypatch.setattr(personal_keys, "_generation", {})
    kv = personal_keys.PersonalKeyVault()
    key_id = str(uuid.uuid4())
    kv.write("alice", key_id, "old-value")
    real_read = vault.read_secret_version

    def read_then_delete(path, mount_point, raise_on_deleted_version=True):
        resp = real_read(path, mount_point, raise_on_deleted_version)
        kv.delete("alice", key_id)  # another request deletes the key while this read runs
        return resp

    vault.read_secret_version = read_then_delete
    assert kv.read("alice", key_id) == "old-value"
    vault.read_secret_version = real_read
    # The deleted value was not cached: the next read goes to Vault and finds nothing.
    assert kv.read("alice", key_id) is None
