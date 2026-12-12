# FR-6.13, Kill at a deadline

| ID | Requirement | |
|---|---|---|
| FR-6.13 | Given a timeout, spawn shall kill a child still running when it passes, together with its whole process group when it was given a group or session of its own and alone otherwise, whether or not the caller is waiting for it; a child that ended first, and anything it started, shall be left as they are. | [A] |
