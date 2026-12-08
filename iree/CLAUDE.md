# IREE

IREE (Intermediate Representation Execution Environment) is a retargetable
MLIR-based compiler and runtime. The git repo lives in `iree/` within this
workspace directory.

## Local tracking

Use agent-board for nontrivial work. Keep every campaign database
at the durable project root shared by the worktrees, outside Git.
Verify with `agent-board where`. If absent, use `agent-board init "$project_root"`.
New projects default to `.agent-board/main.sqlite3`. Keep named campaign databases
beside it permanently. In a swarm, use only the assigned board.
Find or create an issue before work, update it with evidence and close
it after verification. Keep local issue IDs out of source and commits
unless the user explicitly requests them.
