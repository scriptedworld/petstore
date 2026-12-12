# FR-7.14, OTLP export

| ID | Requirement | |
|---|---|---|
| FR-7.14 | `export` shall send a `StatsRecorder`'s metrics over OTLP/HTTP, through the OpenTelemetry SDK's periodic reader, to OTEL_EXPORTER_OTLP_METRICS_ENDPOINT as given with OTEL_EXPORTER_OTLP_METRICS_HEADERS, or else to OTEL_EXPORTER_OTLP_ENDPOINT with /v1/metrics added and OTEL_EXPORTER_OTLP_HEADERS, read through `getenv`, each header list percent-decoded with a + kept and a malformed pair skipped; with neither endpoint set it shall send nothing, and closing it shall do nothing. | [A] |
