# FR-7.15, Exported shapes

| ID | Requirement | |
|---|---|---|
| FR-7.15 | `export` shall send each `Counter` as an int cumulative monotonic sum under its name, and each `Measure` as gauges `<name>.count` (int) and `<name>.total`, and, once it has an observation, `<name>.min`, `.max`, `.mean`, `.stdev`, and one `<name>.under` point per declared threshold with attribute `le`, valued at the share at or below it, under a resource with `service.name` and `host.name` as given: the names, kinds and values `tests/data/metrics-export.json` holds, which are spackler's `metrics.Export`'s. | [A] |
