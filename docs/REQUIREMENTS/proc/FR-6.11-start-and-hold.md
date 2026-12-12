# FR-6.11, Start and hold

| ID | Requirement | |
|---|---|---|
| FR-6.11 | spawn shall start the program and return its running child, with its pid, without waiting for it: each of its streams a pipe, null, a given file or this process's own, as the caller chose, text unless asked for bytes; in a given directory and environment; a piped standard input staying open until the caller closes it; and a program that cannot be started shall be the OSError the system gave. | [A] |
