"""Native OpenTelemetry instrumentation (``[observability] tracing = "otel"``), off by default.

Keep this package free of OpenTelemetry imports at import time: the SDK and the exporters
(``cuga[otel]``) are imported only inside ``bootstrap.init_otel()``.
"""
