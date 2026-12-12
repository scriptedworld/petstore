# FR-7.18, Interval and close

| ID | Requirement | |
|---|---|---|
| FR-7.18 | An `Exporter` shall send every `interval` seconds while it is open, a reset counter's sum falling at the next send, and `close` shall send what is recorded at that moment, stop sending, and raise `StatsError` when that send fails or is not finished within its `timeout`; a second `close` shall raise what the first raised. | [A] |
