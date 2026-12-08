# LLVM Project Organization

LLVM is a compiler framework, implemented in C++, Python, and C. The git repo
uses worktrees placed in `~/llvm/`. The primary cmake build dir is under `build/`.

Enabled projects: `mlir;clang;clang-tools-extra;flang;lld;lldb`.
Targets: `X86;AMDGPU`. Build type: `RelWithDebInfo`.

To rebuild: `ninja -C build`.
To run tests for a specific project: `ninja -C build check-mlir` (or `check-clang`, `check-llvm`, etc.).

## Local tracking

Use the agent-board skill for nontrivial work. Run `board where` and keep
the workspace board outside Git. If none exists, run `board init`.
Find or create an issue before work, update it with evidence and close
it after verification. Keep local issue IDs out of source and commits
unless the user explicitly requests them.
