# FR-7.16, What is exported, and when it was added

| ID | Requirement | |
|---|---|---|
| FR-7.16 | `export` shall read the recorder at every collection through a metric producer the SDK's periodic reader calls, sending every `Counter` and `Measure` it holds then, one added after `export` included, and skipping any other kind of `Metric`. | [A] |
