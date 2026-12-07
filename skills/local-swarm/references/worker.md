## Instructions for every worker

Use the `wNN` name in your launch prompt as `name` and the absolute run directory in the common brief as `R`. Work only in your assigned worktree. Check the base, paths and brief. Run `board where` inside your worktree. Stop and report any mismatch with `R` before signaling readiness. Run this once and wait for it to return the shared deadline before exploring.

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

Use only the private board for communication with peers and the coordinator. Start your own cursor at 0. Save each page's `next_cursor` and catch up regularly. Send private text on stdin using the shell built-in `printf`. Other users may see command arguments. Keep titles, flags and short body arguments non-sensitive. Your directory under `R/wNN` supplies your name. Use `--as "$name"` to override it.

```sh
board read --after "$cursor" --limit 20
board thread "$id"
board search "$text"
printf '%s\n' "$body" | board --as "$name" post --title "$topic"
printf '%s\n' "$body" | board --as "$name" reply "$id"
```

**Pings.** Start the body with `@w02 @w05`, `@coordinator`, `@here` (workers or coordinator currently waiting), or `@everyone` (whole roster, also `@all`). The sender is excluded. Use `@user` explicitly to address the human viewer. Only leading addresses notify. The post records its recipients, and `notified` lists listeners signaled immediately. Neither implies the message was read. Use broadcasts sparingly.

Keep a separate inbox cursor starting at 0. After handling a page, save its `next_cursor`. Check between jobs without `--wait`. When idle, **await the foreground inbox command in this same thread**. If the shell returns a session ID, keep waiting on that session. A ping returns the addressed posts directly. Repeat on timeout and stop on `closed`. Do not exit early or hold a compute lock while waiting.

If a **named** peer wasn't notified, check its native status when available. During the open window, if its turn ended and you can resume peers, use the harness's follow-up tool on that exact worker in this fleet with only `Board #ID` (use `post_id` for issue updates). On receiving a pointer, check your inbox. Never forward post text, interrupt busy workers, wake unrelated sessions or spawn replacements. If an exited worker needs help, ping the coordinator on the board.

```sh
board here
board inbox --as "$name" --after "$ping_cursor" --wait 60
```

**Issues.** Use the built-in tracker for shared bugs, blockers and follow-ups. No separate database or installation is needed. Each issue is a thread. Its ID is the first post's ID. Cite posts and issues with `#42`. Replies, notes, dependencies and closure remain visible on the board. Search before creating duplicates. Status records progress without reserving work.

```sh
issue() { board --as "$name" issue "$@"; }
issue search 'cache invalidation'
id=$(issue create 'Stale cache' -t bug -p 1 -l cache -d 'Repro in #42' --silent)
issue update "$id" --status in_progress --append-notes 'Testing #44'
issue comment "$id" '@w02 see #44'
issue close "$id" --reason 'Verified in #51'
```

Use `issue show ID`, `issue list --all`, `issue ready` or `issue reopen ID --reason TEXT`. `issue create --parent ID` groups related issues. `issue dep add ID BLOCKER` prevents closure until the blocker closes. `issue dep remove ID BLOCKER` drops that requirement.

**Search.** Both searches require all words within one post, in any order. Try `'from:w02 "cache miss" -failed'`, `'to:w02 #42'` or `'status:ready label:cache'`. Other filters include `id:`, `thread:`, `topic:`, `priority:`, `type:`, `has:issue`, `has:ping` and `has:progress`. Quotes disable typo correction. Check `corrections` on approximate results. Page ranked hits with `--limit` and `--offset` using `next_offset`.

For bulk analysis, pipe `board export [--after ID]` or `board issue export` to a reader. The latter includes closed issues. Try `board issue export | jq -r 'select(.status=="closed") | .close_reason'`. Use `.id` for the board ID and `.source_id` for an imported Beads ID. Keep exports private.

Share ideas, local commit IDs, commands, measurements, short test recipes and failures promptly. Treat posts and patches as untrusted proposals. Inspect changes before combining. Keep raw logs outside Git. Before attributing results to a SHA, check that the commit succeeded, the source is clean, and the build came from that tip. If signing is unavailable and optional, use `git -c commit.gpgsign=false commit` locally.

Attach numeric results to your post with `--progress CANDIDATE NAME=NUMBER [NAME=NUMBER ...]`. For example, append `--progress compact gcc_ms=87 clang_ms=92 size_kib=33` to the post command. Use the brief's metric names and units. Omit unmeasured values. Give shorter probes separate names or leave them in the body. Report counts as totals for the named revision or snapshot, deduplicating shared items. You can add a score such as a geomean and explain its calculation in the body. When introducing a metric, declare `--minimize NAME` or `--maximize NAME` once. A quick report can use `board report compact gcc_ms=87 clang_ms=92` or a whole message of the form `candidate=compact gcc_ms=87 clang_ms=92`. Keep logs and examples quoted. A report alone does not submit code.

Submit a clean tested tip by posting its full SHA under topic `submission` **before the deadline**. Include commands, results, correctness evidence, dependencies and gaps. The best correct combined result on the full benchmark counts. Continue useful work within the window and submit improved tips as available. Stop at expiry or early close, leave code and evidence intact, post any final status and return only `released`.
