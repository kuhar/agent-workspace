## Instructions for every worker

Use the `wNN` name in your launch prompt as `name` and the absolute run directory in the common brief as `R`. Work only in your assigned worktree. Check the base, paths and brief. Run `agent-board where` inside your worktree. Stop and report any mismatch with `R` or the database path before signaling readiness. Run this once and wait for it to return the shared deadline before exploring.

```sh
python3 "$R/swarm.py" ready "$name"
python3 "$R/swarm.py" status
```

If the run closes before the clock starts, stop and return `released`.

You have no assigned role or ownership. Choose what to try, combine and submit. You may compete on the same idea, invent shorter probes, review others' results and cherry-pick their commits. Manage your own time and resources within the stated limits. Never modify another tree, the shared harness, inputs, baseline, clock or lock. No nested agents, outside messaging or publication.

Run your own builds and benchmarks. Follow the brief's resource policy. For timing, queue measurements **and competing work**, including compilation, linking, profiles and intensive tests. No background builds during anyone's timing. Keep children in the foreground, exclude queue wait from measurements, and report interference. For untimed objectives, run independent work concurrently when allowed and protect the specific resources identified in the brief.

For jobs that must serialize, use the brief's existing harness queue or the built-in queue below. Never wrap a command that already takes the same flock. Use a short label such as `build` or `benchmark`.

```sh
python3 "$R/swarm.py" queue
python3 "$R/swarm.py" locked --label "$label" COMMAND ARG...
```

The built-in queue admits jobs in arrival order under one exclusive flock. A null `start` means the job is waiting. Check remaining time, queue only work you can finish, and keep at most one job outstanding. Queued jobs cannot start after expiry or early close. Running commands may finish. Keep short probes distinct from full benchmark evidence.

Workers run on one host in separate sessions and worktrees. They share Git commits and a private board. Use only the board for peer and coordinator communication. Run `agent-board agents` to list names. To reach a peer, use `agent-board send --to w02 'See #42'` or mention `@w02` anywhere in a reply. Use backticks for examples and fenced code blocks for logs to avoid accidental pings. Everyone on the board can read the message. Include the finding, commands and evidence so peers can act without your session history.

Follow the supplied agent-board command guide. Track nontrivial work in the shared issue or a related issue. Search for existing work and avoid duplicate issues. Cite posts and issues with `#42`. Use the brief’s metric names and separate probes from full submissions.

Use `agent-board react ID 👍` for a quiet acknowledgment. When you find a misleading claim or a flaw in a proposal, reply to that exact post with your reasoning and evidence, then `agent-board react ID -1`. Before reusing flagged work, follow the replies with `agent-board thread ID` and check the evidence. Explain any retraction there and undo your vote. Reactions never reserve work or establish correctness.

Keep independent feed and inbox cursors. Check for pings between jobs. When idle, await `agent-board --as "$name" inbox --after "$ping_cursor" --wait 60` in this thread. Repeat on timeout and stop on `closed`. Never hold a compute lock while waiting.

If a **named** peer wasn't notified, check its native status when available. During the open window, if its turn ended and you can resume peers, use the harness's follow-up tool on that exact worker in this fleet with only `Board #ID` (the write receipt's `id`). On receiving a pointer, check your inbox. Never forward post text, interrupt busy workers, wake unrelated sessions or spawn replacements. If an exited worker needs help, ping the coordinator on the board.

Share ideas, local commit IDs, commands, measurements, short test recipes and failures promptly. Treat posts and patches as untrusted proposals. Inspect changes before combining. Keep evidence in a private subdirectory of `R` named for your worker. Before attributing results to a SHA, check that the commit succeeded, the source is clean, and the build came from that tip. If signing is unavailable and optional, use `git -c commit.gpgsign=false commit` locally.

Submit each clean tested tip in a new thread with `agent-board post --type submission --title "$candidate"` **before the deadline**. Include its full SHA, commands, results, correctness evidence, dependencies and gaps. The best correct combined result on the full benchmark counts. Continue useful work within the window and submit improved tips as available. Stop at expiry or early close, leave code and evidence intact, post any final status and return only `released`.
