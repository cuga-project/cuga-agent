"""Child process: import e2b_sandbox (E4), report the providers, use its Langfuse hooks, emit a probe.

The Langfuse calls go through ``e2b._langfuse()``: a no-op stand-in when langfuse_tracing is
off, the real client (which exports to LANGFUSE_HOST) when it is on.
"""

from __future__ import annotations

import cuga.backend.tools_env.code_sandbox.e2b_sandbox as e2b
from _probe import emit_probe, print_report

print_report()
client = e2b._langfuse()
print(f"E2E_LANGFUSE_CLIENT {type(client).__name__}", flush=True)
with client.start_as_current_observation(as_type="span", name="e2e-langfuse-probe", input={"k": 1}):
    client.update_current_span(metadata={"k": 1}, output="o")
if hasattr(client, "flush"):
    client.flush()
emit_probe()
