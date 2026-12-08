# LLVM Project Organization

LLVM is a compiler framework, implemented in C++, Python, and C. The git repo
uses worktrees placed in `~/llvm/`. The primary cmake build dir is under `build/`.

Enabled projects: `mlir;clang;clang-tools-extra;flang;lld;lldb`.
Targets: `X86;AMDGPU`. Build type: `RelWithDebInfo`.

To rebuild: `ninja -C build`.
To run tests for a specific project: `ninja -C build check-mlir` (or `check-clang`, `check-llvm`, etc.).

## Local tracking

Use agent-board for nontrivial work. Keep every campaign database
at the durable project root shared by the worktrees, outside Git.
Verify with `agent-board where`. If absent, use `agent-board init "$project_root"`.
New projects default to `.agent-board/main.sqlite3`. Keep named campaign databases
beside it permanently. In a swarm, use only the assigned board.
Find or create an issue before work, update it with evidence and close
it after verification. Keep local issue IDs out of source and commits
unless the user explicitly requests them.
