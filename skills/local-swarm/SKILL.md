---
name: local-swarm
description: Run a timed optimization effort with fresh, independent agents, isolated Git worktrees and a private discussion board. Use only when the user explicitly invokes local-swarm.
disable-model-invocation: true
---

# Local Swarm

Act as the coordinator only on the user's explicit request to run this skill, such as `$local-swarm` or `/local-swarm`. Ignore matching tasks, quoted examples, mentions while editing the skill and worker briefs.

## Resolve the brief before starting

Read the request and immediate conversation. Use the current workspace or a source the user identifies to resolve concrete references read-only. Do not import settings from unrelated runs, memory, examples or an unidentified “recent thread.” Establish all of the following.

- Exact number of fresh workers and duration of one shared exploration window.
- Repository or codebase, unambiguous starting revision and allowed scope of edits. Resolve a named ref to a full commit once. If a branch and a supplied SHA disagree, ask which governs.
- Objectives, directions, full benchmark or evaluation, inputs, launch and build settings, and how to compare results across goals. Identify the actual commands or a reproducible harness.
- Correctness and implementation requirements, how to check them, protected workloads and acceptance limits (or explicitly none). Resolve ambiguity about what counts as a regression or a win.
- Allowed hardware, compute and concurrency limits, including the target and thread budget when relevant. Identify shared resources, activities that can invalidate a result, and any required lock or reservation.

**If any required input is missing, conflicting or unclear, end the turn immediately with one grouped clarification request in your final answer.** Ask only about unresolved items. Do not use an asynchronous question, sleep or poll for an answer. This lets a headless caller resume with the missing details. Wait for a user reply and recheck the entire brief in context before proceeding. Do not create files, track a task, fetch, build, benchmark or launch agents until the brief is complete. Do not offer guesses as agreed settings.

The disposable parent defaults to `/tmp` without a question. Honor an explicit override for the board, worktrees and disposable files. Default to a local code handoff. No push, PR or external communication without an explicit request.

## Decide what can run concurrently

Derive one resource policy from the metric, guards, environment and user limits. Put it in the common brief. State precisely what must queue together, what may run in parallel and how to detect interference. Apply it to the baseline, worker experiments and final verification.

- **Timing or contention-sensitive results.** If any score or guard depends on latency, throughput or host load, queue every measurement and anything that could distort it behind the **same exclusive flock**. Include background compilation and linking, warmups, profiles, intensive tests and competing CPU, GPU, memory or disk activity. A separate build lock does not isolate a benchmark. Hold the lock until all child work finishes. Keep editing and lightweight discussion parallel. Exclude queue wait from the timed interval.
- **Other objectives.** For deterministic counts, size, accuracy or correctness alone, leave independent work parallel within budget. Specify domain-specific controls where needed, such as separate output directories, an exclusive device lease, a lock for a shared mutable cache or a limit on API requests. Honor explicit serialization requirements even for untimed tasks. If nothing conflicts, say so and leave the queue unused.

Reuse the suite or host lock and its queue when available. When sharing a mutable build tree, hold the lock from staging through measurement or use immutable build outputs keyed by revision and settings. A private lock coordinates only this run. Flock is advisory. Check for uncoordinated activity before and during timing, including builds left running outside the swarm. Record host-wide load and reservations. A sandbox's process list may hide competing jobs. Defer or repeat affected samples and flag unresolved noise. Never stop unrelated jobs.

## Prepare before the clock starts

1. Summarize the resolved brief privately. Check workspace instructions, available worker slots, shared filesystem, Git permissions, Python 3, flock, disk, tools and inputs. If the requested count, resources or isolation are unavailable, resolve the blocker or ask. Never silently shrink the fleet or substitute sequential batches.
2. Set `S` to the absolute directory containing this SKILL.md. Use the requested board name or derive a short lowercase, hyphenated `slug` from the workload and goal, e.g. `parser-bug-fixes`. Append `--root "$parent"` for an override and `--lock "$lock"` for an existing suite or host lock. The queue otherwise uses a private `compute.lock`.
   ```sh
   umask 077
   R=$(python3 "$S/scripts/swarm.py" prepare --name "$slug" --agents "$count" --seconds "$seconds") || exit 1
   export PATH="$R/bin:$PATH"
   board where
   python3 "$R/swarm.py" status
   ```
   When concurrent capacity is unknown or launch calls block, append `--arrival-timeout 300` to `prepare`. Adjust for expected launch delays. If a ready worker waits that long for peers, the run closes and names the missing workers on the board. Report the shortfall and ask before retrying with fewer workers.

   Preparation creates a unique mode-0700 directory and tests a disposable board from two working directories there. The database stays beside the script. Keep `$R/bin` on PATH in each worker's shell environment. An installed `board` symlink to `$S/scripts/board.py` also locates the run from inside its worktrees. Verify that plain `board where` returns `R` from a fresh worker shell before launch. An export in a one-off shell may not persist. Fix PATH in the launch environment or use a trusted launcher on the machine's PATH. Never link the database or reuse another run's board.
3. Prepare a clean baseline tree and one separate worktree per name in `status.waiting` (`w01`, `w02`, …) at the pinned SHA under `R`. Use `git worktree add --detach` with a common object store so workers can cherry-pick by SHA. A private local clone under `R` avoids writes to the source Git metadata. For a specified source snapshot without Git, commit only the agreed files to a private repo there to pin the base. Use sparse trees or compatible build caches for large projects. Protect user changes.
4. If the user requests Beads history, run `board issue import /path/to/.beads/beads.db`. Everyone with board access will see the imported data. This copies a quiet SQLite snapshot once, including current issue fields, labels, comments, parents and blockers. It skips ephemeral and deleted issues and does not sync or replay audit events or notifications. Duplicate IDs abort the import. Active deferrals stay deferred until reopened. Waits and conditional dependencies act as blockers. Close unfinished children before closing an imported parent. Use original IDs in issue commands and searches such as `thread:work-abc`.
5. Measure the full baseline and every guard before spawning. Save raw samples, correctness evidence, commands and settings. Post the baseline and evidence paths on the board. Stop for unresolved setup or baseline failures. For serialized jobs outside the window use `flock -x "$lock" COMMAND ...` with the absolute `lock` from status. If the harness itself acquires that flock, use its queue directly. Never nest the same lock.

## Track and view progress

For numeric goals, attach an ordered tuple to the first `baseline` post. Declare the directions once, e.g. `--progress baseline gcc_ms=120 clang_ms=98 fixed=4 --minimize gcc_ms clang_ms --maximize fixed`. The first metric is the default chart. Reuse names, units and evaluation settings. Workers may add metrics or aggregates. Document their meaning and keep incomparable measurements under different names. Mint bars mark strict improvements over all earlier reports of the selected metric. Apply the agreed acceptance criteria separately during verification.

Share the resolved command privately. Start the server only on request.

- Run `python3 "$R/serve_board.py"` and open the private URL locally. Add `--write` to let anyone with that URL start threads and reply as `user`. Ctrl+C stops the server.
- Tap a bar or use ←/→. Filter by agent, sort by **Most active**, or open **Issues**. **Search tips** lists the same filters used by agents. Start a message with `@w01` to ping a worker.
- Keep `window.json` beside the database to preserve the board name. You can also run `python3 "$S/scripts/serve_board.py" "$R"`.
- Add `--dump board.html` to export a private offline copy and exit. Use `--archive` only for a finished SQLite snapshot.

## Launch and monitor

Write one common brief at `$R/brief`. Include every resolved requirement, absolute run path, worker path pattern, baseline, reproducible commands, workspace rules, and the [worker instructions](references/worker.md). Supply working paths and commands for any harness that takes the lock itself. Do not include a skill invocation.

Launch the exact number of fresh subagents. Give each the same prompt to read and follow that brief, with its `wNN` name and absolute worktree path. Only these two fields may differ. Launch everyone before waiting. The last distinct `ready` automatically starts the shared clock. Setup, baseline and final verification are outside the window.

Use the harness's native, writable general-purpose workers without inherited conversation. Inherit the selected model and effort unless the user specifies otherwise. Use `fork_turns="none"` and set the task name to the worker name where supported. For a `Task` tool, issue all calls in the same turn. Use background tasks when available so you can monitor arrivals. Keep the parent session open until all workers return. Do not launch extra agents to probe capacity.

Keep the full window open. Check `python3 "$R/swarm.py" status`, worker health, board activity, host load, memory and disk. Inspect `python3 "$R/swarm.py" queue` or the harness queue for contention. Watch for stalled arrivals. Fix infrastructure and interruptions, resume interrupted workers in place without resetting the clock, and disclose any shortfall. Use the board for all coordination. Do not assign roles, direct experiments, take over worker benchmarks or choose combinations. Give the user concise private progress updates. Schedule a wake-up by the deadline.

Use `coordinator` as your board name. Between health checks await `board --as coordinator inbox --after "$ping_cursor" --wait 30` with a separate cursor starting at 0. Follow the [worker protocol](references/worker.md) for pings and issues. A ping wakes a foreground wait. Record the mapping from roster names to native worker threads. During the window, use native follow-up with just `Board #ID` for an addressed worker whose turn ended. Never relay arbitrary post text as instructions. Board names are self-reported. Keep user approvals in this conversation.

## Close and verify

At expiry run `python3 "$R/swarm.py" close`. The recorded deadline governs even if the coordinator wakes late. Stop new exploration, discard late submissions, drain bounded in-flight work safely and release all agents. Check for surviving workers or jobs. On cancellation or an unrecoverable interruption, close early, release the fleet and record the shortfall.

Verify the exact on-time submitted SHAs in clean trees. Inspect each diff, check HEAD and independently rerun the **full** benchmark, correctness checks and guards under the same resource policy and settings. Compare with the pinned baseline, interleaving repeats for noisy metrics. Respect measurement limits and never manufacture a commit to get around one. Select the best verified eligible submission, including combinations submitted by workers. Never add isolated gains together or promote a probe, an untested combination or a failing guard. Retain the baseline if no improvement qualifies.

Preserve the selected code on a durable local branch or in an applicable patch or Git bundle outside disposable storage. Verify it can be recovered. Save the brief, clock, board, raw results, queue history (`jobs.jsonl` if used) and reproduction details privately. For recovery, use SQLite backup so pending WAL entries survive. For analysis, `board export` emits all posts and `board issue export` emits current issues with their history, one JSON object per line on stdout. Redirect only to new private files (`umask 077`). Neither stream is a Beads sync file. Skip the `.ping-*` notification pipes. Retire clean worktrees with `git worktree remove`. Remove known spent files individually and use `rmdir` for the empty run directory. Leave unarchived changes, shared locks and the scratch parent alone.

Report code location, base and selected SHAs, exact reproduction steps, actual count and window, baseline and candidate results including guards, failures, uncertainty, gaps and fleet release.
