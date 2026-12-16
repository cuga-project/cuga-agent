"""Routes under /api/me for personal API keys: ownership, limits, Vault order, proxy stripping."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from fastapi import FastAPI

from cuga.backend.secrets import personal_keys
from cuga.backend.server import personal_keys_routes as routes
from cuga.backend.server.auth import require_chat_access
from cuga.backend.server.auth.models import UserInfo
from cuga.backend.storage import facade, personal_keys_store as pks
from cuga.backend.tools_env.registry import mcp_gateway

pytestmark = pytest.mark.unit

SECRET = "ghp_SuperSecretValue123"  # pragma: allowlist secret
GW = "inst-1"


class FakeVault:
    """In-memory stand-in for PersonalKeyVault (sync, like the real one)."""

    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}
        self.fail_write = False
        self.fail_delete = False
        self.calls: list[tuple[str, str, str]] = []

    def write(self, owner_id: str, key_id: str, value: str) -> None:
        self.calls.append(("write", owner_id, key_id))
        if self.fail_write:
            raise RuntimeError("vault is down")
        self.data[(owner_id, key_id)] = value

    def read(self, owner_id: str, key_id: str) -> str | None:
        return self.data.get((owner_id, key_id))

    def delete(self, owner_id: str, key_id: str) -> None:
        self.calls.append(("delete", owner_id, key_id))
        if self.fail_delete:
            raise RuntimeError("vault is down")
        self.data.pop((owner_id, key_id), None)


@pytest.fixture
def vault(monkeypatch):
    fake = FakeVault()
    monkeypatch.setattr(routes, "_vault", lambda: fake)
    return fake


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "keys.db"
    monkeypatch.setattr(facade, "_storage_facade", None)
    monkeypatch.setattr(facade, "_storage_mode", lambda: "local")
    monkeypatch.setattr(facade, "_local_db_path", lambda: str(path))
    monkeypatch.setattr(facade, "_postgres_url", lambda: "")
    yield path
    facade.get_storage().get_relational_store("config").close_sync()


@pytest.fixture
def who():
    """Mutable current user: ``who.sub = "bob"`` switches the caller."""

    class _Who:
        sub: str | None = "alice"
        roles: list[str] | None = None

    return _Who()


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(personal_keys, "enabled", lambda: True)


@pytest.fixture
async def client(db, vault, who, enabled):
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_chat_access] = lambda: (
        UserInfo(sub=who.sub, roles=who.roles) if who.sub else None
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _create(client, name="github", value=SECRET, **extra):
    return await client.post("/api/me/keys", json={"name": name, "value": value, **extra})


async def test_routes_404_when_disabled(db, vault, who, monkeypatch):
    monkeypatch.setattr(personal_keys, "enabled", lambda: False)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_chat_access] = lambda: UserInfo(sub="alice")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        kid = str(uuid.uuid4())
        responses = [
            await c.get("/api/me/keys"),
            await c.post("/api/me/keys", json={"name": "a", "value": "v"}),
            await c.put(f"/api/me/keys/{kid}", json={"name": "b"}),
            await c.delete(f"/api/me/keys/{kid}"),
            await c.get("/api/me/key-targets"),
            await c.put(
                "/api/me/key-targets", json={"gateway_instance_id": GW, "server": "s", "key_id": kid}
            ),
            await c.request("DELETE", "/api/me/key-targets", json={"gateway_instance_id": GW, "server": "s"}),
        ]
    assert [r.status_code for r in responses] == [404] * 7
    assert vault.calls == []


async def test_no_signed_in_user_is_401(client, who):
    who.sub = None
    assert (await client.get("/api/me/keys")).status_code == 401


async def test_create_then_list_never_returns_value(client, vault):
    created = await _create(client, description="work")
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {"id", "name", "description", "created_at", "updated_at", "targets"}
    assert body["name"] == "github" and body["description"] == "work" and body["targets"] == []
    assert vault.data[("alice", body["id"])] == SECRET

    listed = await client.get("/api/me/keys")
    assert listed.status_code == 200
    assert [k["id"] for k in listed.json()] == [body["id"]]
    for response in (created, listed):
        assert SECRET not in response.text


async def test_create_with_targets_binds_them(client):
    created = await _create(client, targets=[{"gateway_instance_id": GW, "server": "github"}])
    assert created.status_code == 201
    assert created.json()["targets"] == [{"gateway_instance_id": GW, "server": "github"}]
    listed = (await client.get("/api/me/keys")).json()
    assert listed[0]["targets"] == [{"gateway_instance_id": GW, "server": "github"}]


async def test_value_too_long_rejected(client, vault):
    r = await _create(client, value="x" * 8193)
    assert r.status_code == 422
    assert "x" * 100 not in r.text
    assert vault.data == {}
    assert (await _create(client, value="x" * 8192)).status_code == 201


async def test_multibyte_value_counts_bytes(client):
    assert (await _create(client, name="a", value="é" * 4097)).status_code == 422


@pytest.mark.parametrize("name", ["a/b", "", "x" * 65, "has space", "ü", "ok\n", "x" * 64 + "\n"])
async def test_bad_name_rejected(client, name):
    r = await _create(client, name=name)
    assert r.status_code == 422
    assert SECRET not in r.text


@pytest.mark.parametrize("bad", ["", "   ", "line1\nline2", "with\rcr", "nul\x00byte"])
async def test_bad_value_rejected_without_echo(client, bad):
    r = await _create(client, value=bad)
    assert r.status_code == 422
    assert "line1" not in r.text


@pytest.mark.parametrize("bad", ["tök€n-value", "ключ", "a\u2028b", "tab\there"])
async def test_non_printable_ascii_value_rejected_with_fixed_message(client, vault, bad):
    r = await _create(client, value=bad)
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "value must contain only printable ASCII characters (no line breaks or control characters)"
    )
    assert bad not in r.text
    assert vault.data == {}


async def test_value_is_stripped_before_it_is_saved(client, vault):
    assert (await _create(client, value="  abc-123\n")).status_code == 201
    assert list(vault.data.values()) == ["abc-123"]


async def test_description_too_long_rejected(client):
    assert (await _create(client, description="d" * 257)).status_code == 422


async def test_malformed_body_does_not_echo_value(client):
    r = await client.post(
        "/api/me/keys",
        content='{"name": "a", "value": "' + SECRET + '"',
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 422
    assert SECRET not in r.text
    r = await client.post("/api/me/keys", json={"name": "a", "value": 123})
    assert r.status_code == 422


@pytest.mark.parametrize(
    "content_type",
    [
        None,
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=x",
        "application/jsonx",
        "application/json-patch+json",
        "application/json; boundary=x",
    ],
)
async def test_body_routes_require_json_content_type(client, vault, content_type):
    kid = (await _create(client)).json()["id"]
    await client.put("/api/me/key-targets", json={"gateway_instance_id": GW, "server": "s", "key_id": kid})
    vault.calls.clear()
    headers = {"content-type": content_type} if content_type else {}
    requests = [
        ("POST", "/api/me/keys", {"name": "form", "value": SECRET}),
        ("PUT", f"/api/me/keys/{kid}", {"name": "renamed", "value": SECRET}),
        ("PUT", "/api/me/key-targets", {"gateway_instance_id": GW, "server": "other", "key_id": kid}),
        ("DELETE", "/api/me/key-targets", {"gateway_instance_id": GW, "server": "s"}),
    ]
    for method, url, body in requests:
        r = await client.request(method, url, content=json.dumps(body), headers=headers)
        assert r.status_code == 415, (method, url, r.text)
        assert r.json()["detail"] == routes._NOT_JSON
        assert SECRET not in r.text
    assert vault.calls == []
    listed = (await client.get("/api/me/keys")).json()
    assert [(k["name"], k["targets"]) for k in listed] == [
        ("github", [{"gateway_instance_id": GW, "server": "s"}])
    ]


@pytest.mark.parametrize(
    "content_type", ["application/json", "application/json; charset=utf-8", "Application/JSON;charset=UTF-8"]
)
async def test_json_content_type_with_optional_charset_is_accepted(client, content_type):
    r = await client.post(
        "/api/me/keys",
        content=json.dumps({"name": "a", "value": SECRET}),
        headers={"content-type": content_type},
    )
    assert r.status_code == 201


async def test_name_taken_is_409_and_leaves_no_vault_entry(client, vault):
    assert (await _create(client)).status_code == 201
    r = await _create(client, value="other")
    assert r.status_code == 409
    assert len(vault.data) == 1
    # another user may reuse the name
    assert (await client.get("/api/me/keys")).status_code == 200


async def test_db_failure_on_create_removes_vault_entry(client, vault, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(pks, "create_key", boom)
    r = await _create(client)
    assert r.status_code == 500
    assert SECRET not in r.text
    assert vault.data == {}
    assert [c[0] for c in vault.calls] == ["write", "delete"]


async def test_update_name_description_and_value(client, vault):
    kid = (await _create(client)).json()["id"]
    r = await client.put(
        f"/api/me/keys/{kid}", json={"name": "renamed", "description": "d", "value": "new-v"}
    )
    assert r.status_code == 200
    assert r.json()["name"] == "renamed" and r.json()["description"] == "d"
    assert "new-v" not in r.text
    assert vault.data[("alice", kid)] == "new-v"

    r = await client.put(f"/api/me/keys/{kid}", json={"description": "only"})
    assert r.status_code == 200 and r.json()["name"] == "renamed"
    assert vault.data[("alice", kid)] == "new-v"  # value untouched


async def test_update_to_taken_name_is_409_and_keeps_value(client, vault):
    await _create(client, name="one")
    kid = (await _create(client, name="two", value="v2")).json()["id"]
    r = await client.put(f"/api/me/keys/{kid}", json={"name": "one", "value": "new"})
    assert r.status_code == 409
    assert vault.data[("alice", kid)] == "v2"


async def test_update_rejects_empty_body_and_bad_fields(client):
    kid = (await _create(client)).json()["id"]
    assert (await client.put(f"/api/me/keys/{kid}", json={})).status_code == 422
    assert (await client.put(f"/api/me/keys/{kid}", json={"name": "a/b"})).status_code == 422
    assert (await client.put(f"/api/me/keys/{kid}", json={"value": "x" * 8193})).status_code == 422


async def test_cannot_touch_other_users_key(client, vault, who):
    kid = (await _create(client)).json()["id"]
    who.sub = "bob"
    assert (
        await client.put(f"/api/me/keys/{kid}", json={"name": "mine", "value": "stolen"})
    ).status_code == 404
    assert (await client.delete(f"/api/me/keys/{kid}")).status_code == 404
    bind = await client.put(
        "/api/me/key-targets", json={"gateway_instance_id": GW, "server": "github", "key_id": kid}
    )
    assert bind.status_code == 404
    assert (await client.get("/api/me/keys")).json() == []
    assert vault.data == {("alice", kid): SECRET}
    assert await pks.list_targets("", "bob") == []
    who.sub = "alice"
    assert (await client.get("/api/me/keys")).json()[0]["name"] == "github"


async def test_non_uuid_key_id_is_404(client):
    assert (await client.put("/api/me/keys/not-a-uuid", json={"name": "x"})).status_code == 404
    assert (await client.delete("/api/me/keys/not-a-uuid")).status_code == 404


async def test_delete_removes_vault_entry_and_targets(client, vault):
    kid = (await _create(client, targets=[{"gateway_instance_id": GW, "server": "github"}])).json()["id"]
    r = await client.delete(f"/api/me/keys/{kid}")
    assert r.status_code == 204
    assert vault.data == {}
    assert await pks.list_targets("", "alice") == []
    assert (await client.get("/api/me/keys")).json() == []
    assert (await client.delete(f"/api/me/keys/{kid}")).status_code == 404


async def test_delete_orders_vault_before_db(client, vault, monkeypatch):
    kid = (await _create(client)).json()["id"]
    order: list[str] = []
    real = pks.delete_key

    async def spy(*a, **k):
        order.append("db")
        return await real(*a, **k)

    monkeypatch.setattr(pks, "delete_key", spy)
    monkeypatch.setattr(vault, "delete", lambda o, k: order.append("vault"))
    assert (await client.delete(f"/api/me/keys/{kid}")).status_code == 204
    assert order == ["vault", "db"]


async def test_delete_vault_failure_is_503_and_retry_works(client, vault):
    kid = (await _create(client, targets=[{"gateway_instance_id": GW, "server": "github"}])).json()["id"]
    vault.fail_delete = True
    r = await client.delete(f"/api/me/keys/{kid}")
    assert r.status_code == 503
    assert SECRET not in r.text
    # nothing changed: the key and its target are still listed, the value is still in Vault
    listed = (await client.get("/api/me/keys")).json()
    assert [k["id"] for k in listed] == [kid]
    assert listed[0]["targets"] == [{"gateway_instance_id": GW, "server": "github"}]
    assert vault.data == {("alice", kid): SECRET}

    vault.fail_delete = False
    assert (await client.delete(f"/api/me/keys/{kid}")).status_code == 204
    assert (await client.get("/api/me/keys")).json() == []
    assert vault.data == {}


async def test_delete_db_failure_is_503_and_retry_works(client, vault, monkeypatch):
    kid = (await _create(client)).json()["id"]
    real = pks.delete_key

    async def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(pks, "delete_key", boom)
    r = await client.delete(f"/api/me/keys/{kid}")
    assert r.status_code == 503
    assert SECRET not in r.text
    assert vault.data == {}  # Vault was deleted first
    assert [k["id"] for k in (await client.get("/api/me/keys")).json()] == [kid]  # row still there

    monkeypatch.setattr(pks, "delete_key", real)
    assert (
        await client.delete(f"/api/me/keys/{kid}")
    ).status_code == 204  # Vault delete of a missing entry is fine
    assert (await client.get("/api/me/keys")).json() == []


async def test_bind_and_unbind_target(client):
    kid = (await _create(client)).json()["id"]
    body = {"gateway_instance_id": GW, "server": "github", "key_id": kid}
    assert (await client.put("/api/me/key-targets", json=body)).status_code == 204
    assert await pks.get_bound_key_id("", "alice", GW, "github") == kid
    assert (await client.get("/api/me/keys")).json()[0]["targets"] == [
        {"gateway_instance_id": GW, "server": "github"}
    ]
    r = await client.request(
        "DELETE", "/api/me/key-targets", json={"gateway_instance_id": GW, "server": "github"}
    )
    assert r.status_code == 204
    assert await pks.get_bound_key_id("", "alice", GW, "github") is None
    assert (await client.get("/api/me/keys")).json()[0]["targets"] == []


async def test_unbind_with_key_id_keeps_a_target_rebound_to_another_key(client):
    k1 = (await _create(client, name="one")).json()["id"]
    k2 = (await _create(client, name="two")).json()["id"]
    target = {"gateway_instance_id": GW, "server": "github"}
    await client.put("/api/me/key-targets", json={**target, "key_id": k1})
    await client.put("/api/me/key-targets", json={**target, "key_id": k2})  # rebound to two
    # Removing the target while editing key one leaves key two's binding.
    r = await client.request("DELETE", "/api/me/key-targets", json={**target, "key_id": k1})
    assert r.status_code == 204
    assert await pks.get_bound_key_id("", "alice", GW, "github") == k2
    r = await client.request("DELETE", "/api/me/key-targets", json={**target, "key_id": k2})
    assert r.status_code == 204
    assert await pks.get_bound_key_id("", "alice", GW, "github") is None
    bad = await client.request("DELETE", "/api/me/key-targets", json={**target, "key_id": 5})
    assert bad.status_code == 422


async def test_bind_rebinds_to_another_key(client):
    k1 = (await _create(client, name="one")).json()["id"]
    k2 = (await _create(client, name="two")).json()["id"]
    for kid in (k1, k2):
        await client.put(
            "/api/me/key-targets", json={"gateway_instance_id": GW, "server": "s", "key_id": kid}
        )
    assert await pks.get_bound_key_id("", "alice", GW, "s") == k2


@pytest.mark.parametrize(
    "body",
    [
        {"gateway_instance_id": "bad id!", "server": "s"},
        {"gateway_instance_id": GW, "server": ""},
        {"gateway_instance_id": GW},
    ],
)
async def test_bad_target_rejected(client, body):
    kid = (await _create(client)).json()["id"]
    assert (await client.put("/api/me/key-targets", json={**body, "key_id": kid})).status_code == 422
    assert (await client.request("DELETE", "/api/me/key-targets", json=body)).status_code == 422


async def test_vault_failure_returns_503_without_value(client, vault):
    vault.fail_write = True
    r = await _create(client)
    assert r.status_code == 503
    assert SECRET not in r.text
    assert (await client.get("/api/me/keys")).json() == []  # no DB row left

    vault.fail_write = False
    kid = (await _create(client)).json()["id"]
    vault.fail_write = True
    r = await client.put(f"/api/me/keys/{kid}", json={"value": "replacement-secret"})
    assert r.status_code == 503
    assert "replacement-secret" not in r.text


async def test_key_targets_lists_status_for_this_user(client, monkeypatch, who):
    async def fake_targets(*, include_drafts=False):
        return [
            {
                "gateway_instance_id": GW,
                "gateway_host": "gw.example.com",
                "server": "github",
                "credential": "personal",
                "agents": ["a1"],
            },
            {
                "gateway_instance_id": GW,
                "gateway_host": "gw.example.com",
                "server": "jira",
                "credential": "personal_or_shared",
                "agents": ["a1", "a2"],
            },
        ]

    monkeypatch.setattr(personal_keys, "available_targets", fake_targets)
    kid = (await _create(client)).json()["id"]
    await client.put(
        "/api/me/key-targets", json={"gateway_instance_id": GW, "server": "github", "key_id": kid}
    )
    items = (await client.get("/api/me/key-targets")).json()
    assert {(i["server"], i["key_id"]) for i in items} == {("github", kid), ("jira", None)}
    assert set(items[0]) == {
        "gateway_instance_id",
        "gateway_host",
        "server",
        "credential",
        "agents",
        "key_id",
    }
    who.sub = "bob"
    assert {i["key_id"] for i in (await client.get("/api/me/key-targets")).json()} == {None}


# --- available_targets (reads published configs of this instance's agents) ---


@pytest.fixture
def published(monkeypatch):
    from cuga.backend.server import config_store

    monkeypatch.setattr(mcp_gateway, "allowed_hosts", lambda: ["gw.example.com"])

    async def agents():
        return [{"agent_id": a, "last_updated": ""} for a in configs]

    async def load(version=None, agent_id="cuga-default"):
        cfg = configs.get(agent_id)
        return (cfg, "1") if cfg is not None else (None, None)

    async def load_draft(agent_id="cuga-default"):
        return drafts.get(agent_id)

    drafts: dict[str, dict] = {}
    configs = _Configs(drafts)
    monkeypatch.setattr(config_store, "list_agents_with_configs", agents)
    monkeypatch.setattr(config_store, "load_config", load)
    monkeypatch.setattr(config_store, "load_draft", load_draft)
    return configs


class _Configs(dict):
    """Published configs by agent id; ``.drafts`` holds draft configs (an agent with only a draft
    is listed too)."""

    def __init__(self, drafts: dict[str, dict]) -> None:
        super().__init__()
        self.drafts = drafts

    def __iter__(self):
        return iter(dict.fromkeys([*super().__iter__(), *self.drafts]))


def _tool(name="gw", instance=GW, servers=None):
    return {
        "name": name,
        "type": "mcp",
        "gateway": {
            "instance_url": f"https://gw.example.com/?instance={instance}",
            "instance_id": instance,
            "run_as": "user",
            "servers": servers or [],
        },
    }


async def test_available_targets_merges_agents_and_filters_credentials(published):
    servers = [
        {"name": "github", "credential": "personal"},
        {"name": "jira", "credential": "personal_or_shared", "shared_ref": "db://jira"},
        {"name": "plain", "credential": "gateway"},
    ]
    published["a1"] = {"tools": [_tool(servers=servers), {"name": "local", "type": "mcp"}]}
    published["a2"] = {"tools": [_tool(servers=servers[:1])]}
    published["a3"] = {"tools": []}
    published["a4"] = {}
    targets = await personal_keys.available_targets()
    by_server = {t["server"]: t for t in targets}
    assert set(by_server) == {"github", "jira"}
    assert by_server["github"] == {
        "gateway_instance_id": GW,
        "gateway_host": "gw.example.com",
        "server": "github",
        "credential": "personal",
        "agents": ["a1", "a2"],
    }
    assert by_server["jira"]["agents"] == ["a1"]
    assert by_server["jira"]["credential"] == "personal_or_shared"


async def test_available_targets_skips_bad_entries_and_separates_instances(published):
    bad_host = _tool(servers=[{"name": "x", "credential": "personal"}])
    bad_host["gateway"]["instance_url"] = "https://evil.example.net/?instance=inst-9"
    published["a1"] = {
        "tools": [
            bad_host,
            _tool(instance="inst-2", servers=[{"name": "github", "credential": "personal"}]),
            _tool(instance="inst-1", servers=[{"name": "github", "credential": "personal"}]),
        ]
    }
    targets = await personal_keys.available_targets()
    assert [(t["gateway_instance_id"], t["server"]) for t in targets] == [
        ("inst-1", "github"),
        ("inst-2", "github"),
    ]


async def test_available_targets_empty_without_agents(published):
    assert await personal_keys.available_targets() == []
    assert await personal_keys.available_targets(include_drafts=True) == []


async def test_available_targets_reads_drafts_only_when_asked(published):
    github = [{"name": "github", "credential": "personal"}]
    jira = [{"name": "jira", "credential": "personal"}]
    published["a1"] = {"tools": [_tool(servers=github)]}
    published.drafts["a1"] = {"tools": [_tool(servers=github + jira)]}
    published.drafts["a2"] = {"tools": [_tool(servers=jira)]}  # never published
    assert [t["server"] for t in await personal_keys.available_targets()] == ["github"]
    targets = {t["server"]: t for t in await personal_keys.available_targets(include_drafts=True)}
    assert set(targets) == {"github", "jira"}
    assert targets["github"]["agents"] == ["a1"]
    assert targets["jira"]["agents"] == ["a1", "a2"]
    assert set(targets["jira"]) == {"gateway_instance_id", "gateway_host", "server", "credential", "agents"}


@pytest.mark.parametrize(
    "roles,servers", [(["ServiceAdmin"], ["github", "jira"]), (["ServiceUser"], ["github"])]
)
async def test_key_targets_show_draft_targets_to_managers_only(
    client, published, who, monkeypatch, roles, servers
):
    from cuga.backend.server.auth import dependencies

    monkeypatch.setattr(dependencies, "_authorization_enabled", lambda: True)
    monkeypatch.setattr(dependencies, "_get_manage_roles", lambda: {"ServiceAdmin", "ServiceOwner"})
    published["a1"] = {"tools": [_tool(servers=[{"name": "github", "credential": "personal"}])]}
    published.drafts["a1"] = {"tools": [_tool(servers=[{"name": "jira", "credential": "personal"}])]}
    who.roles = roles
    items = (await client.get("/api/me/key-targets")).json()
    assert [i["server"] for i in items] == servers


# --- auth config flag ---


async def test_auth_config_reports_flag(monkeypatch):
    from cuga.backend.server import main

    monkeypatch.setattr(personal_keys, "enabled", lambda: True)
    assert json.loads((await main.auth_config()).body)["personal_keys_enabled"] is True
    monkeypatch.setattr(personal_keys, "enabled", lambda: False)
    body = json.loads((await main.auth_config()).body)
    assert body["personal_keys_enabled"] is False
    assert {"enabled", "authorization_enabled"} <= set(body)


# --- /functions/call proxy ---


def test_strip_client_personal_key_removes_header_and_body_fields():
    headers = {
        "X-Upstream-Authorization": "Bearer attacker",
        "authorization": "Bearer ok",
        "content-length": "999",
    }
    body = json.dumps(
        {
            "app_name": "a",
            "function_name": "f",
            "args": {},
            "personal_key": "k",
            "personal_key_target": {"gateway_instance_id": GW, "server": "github"},
            "personal_key_absent": True,
        }
    )
    out_headers, out_body = personal_keys.strip_client_personal_key(headers, body.encode())
    assert "X-Upstream-Authorization" not in out_headers
    assert out_headers["authorization"] == "Bearer ok"
    assert "content-length" not in {h.lower() for h in out_headers}
    # personal_key_absent stays: the Docker/E2B sandbox sends it through the proxy.
    assert json.loads(out_body) == {
        "app_name": "a",
        "function_name": "f",
        "args": {},
        "personal_key_absent": True,
    }


def test_strip_client_personal_key_keeps_personal_key_absent_bytes():
    body = b'{"app_name": "a", "personal_key_absent": true}'
    assert personal_keys.strip_client_personal_key({}, body)[1] == body


def test_strip_client_personal_key_leaves_other_bodies_untouched():
    headers = {"content-length": "5", "x-upstream-authorization": "v"}
    out_headers, out_body = personal_keys.strip_client_personal_key(headers, b"not json")
    assert out_body == b"not json"
    assert out_headers == {"content-length": "5"}
    out_headers, out_body = personal_keys.strip_client_personal_key({}, b'{"a": 1}')
    assert out_body == b'{"a": 1}'  # unchanged bytes when nothing was removed
    out_headers, out_body = personal_keys.strip_client_personal_key({}, b"[1, 2]")
    assert out_body == b"[1, 2]"


async def test_proxy_strips_personal_key(monkeypatch):
    from cuga.backend.server import main

    sent: dict = {}

    class FakeResponse:
        headers = {"content-type": "application/json"}
        status_code = 200

        def json(self):
            return {"ok": True}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, content=None, headers=None, params=None):
            sent.update(url=url, content=content, headers=headers)
            return FakeResponse()

    class FakeRequest:
        headers = {
            "host": "x",
            "X-Upstream-Authorization": "Bearer attacker",
            "content-type": "application/json",
            "content-length": "80",
        }
        query_params: dict = {}

        async def body(self):
            return json.dumps(
                {
                    "app_name": "a",
                    "personal_key": "k",
                    "personal_key_target": {"gateway_instance_id": GW, "server": "github"},
                    "personal_key_absent": True,
                }
            ).encode()

    monkeypatch.setattr(main.httpx, "AsyncClient", FakeClient)
    response = await main.proxy_function_call(FakeRequest(), current_user=None)
    assert response.status_code == 200
    assert "x-upstream-authorization" not in {h.lower() for h in sent["headers"]}
    forwarded = json.loads(sent["content"])
    assert forwarded == {"app_name": "a", "personal_key_absent": True}


async def test_create_keeps_vault_value_when_row_cleanup_fails(client, vault, monkeypatch):
    async def bind_fails(*_args, **_kwargs):
        raise RuntimeError("database is down")

    async def delete_fails(*_args, **_kwargs):
        raise RuntimeError("database is down")

    monkeypatch.setattr(pks, "bind_target", bind_fails)
    monkeypatch.setattr(pks, "delete_key", delete_fails)
    r = await client.post(
        "/api/me/keys",
        json={"name": "gh", "value": SECRET, "targets": [{"gateway_instance_id": GW, "server": "github"}]},
    )
    assert r.status_code == 500
    assert r.json()["detail"] == routes._CREATE_PARTIAL
    # The row may still be listed, so its value stays in Vault.
    assert [c[0] for c in vault.calls] == ["write"]
    assert SECRET in vault.data.values()


async def test_update_conflict_or_missing_row_leaves_vault_unchanged(client, vault, monkeypatch):
    kid = (await _create(client)).json()["id"]
    vault.calls.clear()

    async def name_taken(*_args, **_kwargs):
        raise pks.KeyNameTaken("other")

    monkeypatch.setattr(pks, "update_key", name_taken)
    r = await client.put(f"/api/me/keys/{kid}", json={"name": "other", "value": "replacement-secret"})
    assert r.status_code == 409

    async def gone(*_args, **_kwargs):
        return False

    monkeypatch.setattr(pks, "update_key", gone)
    r = await client.put(f"/api/me/keys/{kid}", json={"value": "replacement-secret"})
    assert r.status_code == 404
    assert vault.calls == []
    assert "replacement-secret" not in vault.data.values()


async def test_update_reports_saved_name_when_vault_write_fails(client, vault):
    kid = (await _create(client)).json()["id"]
    vault.fail_write = True
    r = await client.put(f"/api/me/keys/{kid}", json={"name": "renamed", "value": "replacement-secret"})
    assert r.status_code == 503
    assert r.json()["detail"] == routes._UPDATE_VALUE_FAILED
    assert [k["name"] for k in (await client.get("/api/me/keys")).json()] == ["renamed"]
