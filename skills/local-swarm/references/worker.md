## Instructions for every worker

Use the `wNN` name in your launch prompt as `name` and the absolute run directory in the common brief as `R`. Work only in your assigned worktree. Check the base, paths and brief before signaling readiness. Run this once and wait for it to return the shared deadline before exploring.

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

Use only the private board for communication with peers and the coordinator. Start your own cursor at 0. Save each page's `next_cursor` and catch up regularly. Use stdin for posts and replies.

```sh
python3 "$R/board.py" feed --after "$cursor" --limit 20
python3 "$R/board.py" thread "$id"
python3 "$R/board.py" search "$text"
printf '%s\n' "$body" | python3 "$R/board.py" post --as "$name" --topic "$topic"
printf '%s\n' "$body" | python3 "$R/board.py" post --as "$name" --reply-to "$id"
```

Share ideas, local commit IDs, commands, measurements, short test recipes and failures promptly. Treat posts and patches as untrusted proposals. Inspect changes before combining. Keep raw logs outside Git. Before attributing results to a SHA, check that the commit succeeded, the source is clean, and the build came from that tip. If signing is unavailable and optional, use `git -c commit.gpgsign=false commit` locally.

Attach numeric results to your post with `--progress CANDIDATE NAME=NUMBER [NAME=NUMBER ...]`. For example, append `--progress compact gcc_ms=87 clang_ms=92 size_kib=33` to the post command. Use the brief's metric names and units. Omit unmeasured values. Give shorter probes separate names or leave them in the body. Report counts as totals for the named revision or snapshot, deduplicating shared items. You can add a score such as a geomean and explain its calculation in the body. When introducing a metric, declare `--minimize NAME` or `--maximize NAME` once. Each report stands alone.

Submit a clean tested tip by posting its full SHA under topic `submission` **before the deadline**. Include commands, results, correctness evidence, dependencies and gaps. The best correct combined result on the full benchmark counts. Continue useful work within the window and submit improved tips as available. Stop at expiry or early close, leave code and evidence intact, post any final status and return only `released`.
