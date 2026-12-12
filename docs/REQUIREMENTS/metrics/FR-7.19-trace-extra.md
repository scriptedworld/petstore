# FR-7.19, The trace extra

| ID | Requirement | |
|---|---|---|
| FR-7.19 | `petstore.metrics` shall import, record and export nothing when no endpoint is set without OpenTelemetry installed; `export` with an endpoint set and the `petstore[trace]` extra missing shall raise `ImportError` naming the extra. | [A] |
