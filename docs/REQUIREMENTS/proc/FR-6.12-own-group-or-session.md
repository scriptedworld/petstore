# FR-6.12, Own group or session

| ID | Requirement | |
|---|---|---|
| FR-6.12 | spawn shall start the program in a process group or a session of its own when asked, with the child's pid as the group's id, so that a caller whose timed wait on the child raises TimeoutExpired can kill the program and everything it started in that group. | [A] |
