# FR-6.7, Failure names

| ID | Requirement | |
|---|---|---|
| FR-6.7 | petstore.proc shall export Result, the type of a finished run, and Error, Failed and TimeoutExpired, with Failed and TimeoutExpired both kinds of Error, and Child, the type of a running program, with PIPE and DEVNULL for its streams, so a caller names every outcome and every child without importing subprocess. | [A] |
