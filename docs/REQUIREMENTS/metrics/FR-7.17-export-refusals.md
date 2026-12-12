# FR-7.17, Export refusals

| ID | Requirement | |
|---|---|---|
| FR-7.17 | `export` shall raise `StatsError` for an `interval` that is not a positive finite number, an endpoint that is not an http or https URL with a host, and, among the metrics held when it is called, a name that is not a valid OpenTelemetry instrument name and two metrics that would be sent under one name. A metric added after `export` whose name is not valid, or would be sent under a name an earlier-claimed metric already sends under, shall be skipped at every collection and logged once on the `petstore.metrics` logger, and every other metric shall go on being sent. | [A] |
