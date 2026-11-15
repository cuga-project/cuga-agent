"""Native OpenTelemetry instrumentation for CUGA (``[observability.otel]``).

Off by default. See ``facade.py`` for what is and is not recorded. Install the
OpenTelemetry SDK and OTLP exporter with ``pip install cuga[otel]``.

Keep this package stdlib-only at import time: the OTel SDK and exporters are
imported only inside ``bootstrap.init_otel()``.
"""
