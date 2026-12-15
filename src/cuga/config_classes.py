"""Settings whose value lives outside the settings files. Pure data.

Every ``settings.toml`` key whose shipped default is a reference (``env://``,
``db://``, ``vault://``, ``aws://``) is listed here with its class and that default:

* ``secret``: a key, token or password. Any layer that sets a literal value (not a
  reference) is an error at load that names the env var to use.
* ``connection``: an address, certificate path or per-machine connection switch. A
  literal value works but logs a warning, because the value belongs in env.

A unit test checks that this table and the references in ``settings.toml`` match.
Keep this module free of imports: :mod:`cuga.config` loads it at import time.
"""

from __future__ import annotations

SECRET = "secret"
CONNECTION = "connection"

# "section.key" -> (class, shipped default reference)
SETTING_CLASSES: dict[str, tuple[str, str]] = {
    "connections.disable_ssl": (CONNECTION, "env://CUGA_DISABLE_SSL"),
    "connections.ssl_ca_bundle": (CONNECTION, "env://CUGA_SSL_CA_BUNDLE"),
    "storage.embedding.api_key": (SECRET, "env://STORAGE_EMBEDDING_API_KEY"),
    "storage.embedding.base_url": (CONNECTION, "env://STORAGE_EMBEDDING_BASE_URL"),
    "skills.opensandbox_domain": (CONNECTION, "env://OPEN_SANDBOX_DOMAIN"),
    "service_urls.cuga_url": (CONNECTION, "env://CUGA_URL"),
    "service_urls.backend_url": (CONNECTION, "env://CUGA_BACKEND_URL"),
    "service_urls.api_base": (CONNECTION, "env://CUGA_API_BASE"),
}
