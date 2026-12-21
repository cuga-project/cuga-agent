"""Settings whose default is a reference; a literal in a settings file is an error for secrets, a warning otherwise.

Pure data with no imports: :mod:`cuga.config` loads it at import time.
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
    "execution.opensandbox.domain": (CONNECTION, "env://OPEN_SANDBOX_DOMAIN"),
    "service_urls.cuga_url": (CONNECTION, "env://CUGA_URL"),
    "service_urls.backend_url": (CONNECTION, "env://CUGA_BACKEND_URL"),
    "service_urls.api_base": (CONNECTION, "env://CUGA_API_BASE"),
    "server.ssl_keyfile": (CONNECTION, "env://SSL_KEYFILE"),
    "server.ssl_certfile": (CONNECTION, "env://SSL_CERTFILE"),
    "secrets.db_encryption_key": (SECRET, "env://CUGA_SECRET_KEY"),
    "secrets.vault_token": (SECRET, "env://VAULT_TOKEN"),
}
