# review-queue

`review-queue` is a foreground TUI that discovers pull requests with `gh`,
orders their immutable heads by persistent project/author/PR priorities, and
invokes project-owned `review-pr.sh` adapters in a bounded set of managed
wrapper directories.

The scheduler deliberately has no knowledge of the review implementation
behind a launcher. It understands only the versioned queue protocol, process
status, logs, and result JSON.

## Run

```bash
cd "$JAKUB_ENV_DIR"/agent-workspace/tools/review-queue
./bin/review-queue init
./bin/review-queue doctor
./bin/review-queue
```

The first command writes the default configuration to
`${XDG_CONFIG_HOME:-~/.config}/review-queue/config.toml`. Persistent state and
logs live below `${XDG_STATE_HOME:-~/.local/state}/review-queue`.

Project priorities and `start_paused` initialize a new state database. After
that, priority and pause changes made through the TUI are persistent and the
database is authoritative. Changing a configured project name to point at a
different repository is rejected; use a new project name or reset the state
database intentionally.

Use `./bin/review-queue poll --json` for a one-shot discovery pass and
`./bin/review-queue state --json` for a non-interactive snapshot.

Quitting stops launchers and records active reviews as interrupted. On restart,
the next successful GitHub poll retries those reviews once, including in manual
mode, if the PR is still eligible and its revision is unchanged. The retry reuses
the workspace and incremental build output; it starts a new launcher attempt.
Explicitly cancelled reviews stay cancelled. A newer revision requires its own
manual enqueue. Interrupted attempts and their logs remain in the state database.
The dispatcher also reconciles active records whose launcher task has disappeared
while the queue is running.

The queue gives preparation 30 minutes and the run operation six hours by
default. Set `prepare_timeout_seconds` and `run_timeout_seconds` under `[queue]`
to adjust those limits. A timed-out attempt is recorded as failed with its last
phase and log. The queue stops the launcher and local descendants, including
reviewers in separate process groups, and frees the review slot. Enqueue the PR
again to retry. A wrapper with surviving owned processes stays unavailable for
reuse or recycling until the queue confirms those processes have exited.

Use `review-queue watch 12245` or enter a number in the TUI's Include (`n`) dialog
to enqueue a PR by number. With multiple projects configured, the queue checks
each repository and prefers open matches, including drafts. If none are open,
it accepts a unique closed or merged match. If multiple repositories match,
use a full GitHub PR URL; the error lists the matching repositories.
A failed lookup also prevents resolution until it succeeds or you supply a URL.

The scheduler polls once at startup, every configured interval (120 seconds by
default), and when a review job finishes. Completion requests within 30 seconds
of the start of a poll share one follow-up refresh. Shorter configured intervals
still apply, and pressing `g` bypasses this delay. The GitHub query discovers
PRs; once discovered, they remain tracked after pending review requests disappear,
including after another team member submits a review. Later pushes are still
picked up. Automatically discovered PRs that merge, close, become drafts, or no
longer match `include_paths` are removed from waiting work on that poll. Manually
included PRs remain eligible and watched until ignored, regardless of state.
An already-running review is allowed to finish.

The RocJITsu adapter retains review commits in the repository's shared Git
directory before launching reviewers. Saved peanut-review pages and comment
anchors use that durable storage after queue-owned worktrees are recycled.
The shared repository must remain available; the wrapper limit only bounds
temporary checkouts and build directories.

Failed runs automatically release unpinned workspaces after cleanup preflight
passes, even when the wrapper limit has not been reached. Source changes or a
queued retry keep the workspace. Failed cleanup retries wait 60 seconds and do
not change review ordering. Failure records and logs remain in the state
directory; recent failures also reappear in history after restarting the TUI.
Use `n` to enqueue a failed PR again after its workspace has been recycled.

The active-review panel grows to fit retained workspaces, within the terminal's
available height. Short terminals keep the rows scrollable. Reviews keep their
workspace creation order as their status changes. Both tables update changed
cells in place, preserving selection and scrolling on routine refreshes; the
waiting queue still follows dispatch priority.

Both PR lists show GitHub approvals separately from local review rounds:
`You ✓` means the authenticated GitHub account has approved, and `Others N`
counts other approving accounts. `You –` means no current personal approval;
`Approvals ?` means the queue has not fetched that information yet. The values
refresh on each poll and with `g`, using GitHub's latest opinionated reviews
so comments do not replace approvals and dismissed approvals do not count.
The queue requests approvals for up to 25 listed PRs per GraphQL query to
reduce quota usage. For PRs outside the discovery results, it fetches PR
details and approvals together in batches of the same size. It fetches
additional review pages separately for each PR. When a base or head changes,
the queue reads the changed files over REST and verifies the head, base, and
file count again in groups of up to 25 before caching the results.

Both launchers use REST to check the requested revision independently of the
GraphQL discovery quota. Peanut also uses REST for queued PR metadata. If a
review needs inline thread state and GitHub reports an exhausted GraphQL
quota with a reset within an hour, Peanut waits for that reset and retries
the read once. The job retains its slot and build during the wait.

Drag the separator above the bottom activity pane up or down to resize it.
`Alt+Up` and `Alt+Down` grow or shrink it one row at a time. Scroll over the
history pane with the mouse wheel to read the last 50 activity entries.
Resizing keeps space for the queue and adapts when the terminal size changes.

## Dispatch modes

Press `m` to cycle **active → manual → paused**. Space pauses dispatch or resumes
the previous active/manual mode. The selection is saved across restarts.

In manual mode, discovery and polling continue and discovered PRs stay visible
in the waiting pane. Press `r` to enqueue the selected head, or `n` to include
and enqueue a PR. The ▶ marker identifies explicitly enqueued work. Existing
automatic entries stay held; a later push needs a new manual enqueue even for
manually watched PRs. Filters, priorities, concurrency, and storage limits still
apply. Mode changes allow running reviews to finish. Paused mode starts no work,
including manually enqueued reviews.

You can also run `review-queue mode manual` (or `active` / `paused`). For a new
state database, `[queue] start_mode = "manual"` selects the initial mode;
the existing `start_paused` setting is still supported when `start_mode` is
omitted. Saved mode selections take precedence over startup configuration.

## Permanent exclusions

For an unrelated PR, select its queued entry or retained review and press `i`.
Confirming Ignore removes waiting work and excludes future pushed heads of
that PR. The decision is saved in SQLite and survives restarts. A running
review is allowed to finish. Press `n` and enter the PR to include it again.

For recurring categories, edit the project's `query` in
`~/.config/review-queue/config.toml`. The default RocJITsu query includes pending
review requests for either `ROCm/rocjitsu-core-team` or the authenticated GitHub
user directly. It excludes Dependabot and PRs authored by that user:

```toml
query = "draft:false (team-review-requested:ROCm/rocjitsu-core-team OR user-review-requested:@me) -author:app/dependabot -author:@me"
include_paths = ["emulation/", "website/"]
```

Other GitHub search exclusions, such as `-author:LOGIN` or `-label:LABEL`,
can be appended to the same query. Restart the TUI after editing configuration.
Query exclusions affect new automatic discovery. Use `i` to stop tracking an
already discovered PR. Explicitly included PRs remain watched until ignored
with `i`. The TUI's text filter only changes what is displayed and does not
exclude PRs from scheduling.

`include_paths` requires at least one changed file under one of the listed
repository-relative directories. RocJITsu uses `emulation/` (including
`emulation/rocjitsu/website/`) and `website/`. Automatic discovery excludes PRs
touching only other parts of `rocm-systems`, even if the user or team is requested.
Explicit Include (`n`, or `review-queue watch <PR URL>`) allows draft, closed, and
merged PRs, bypasses the path filter, and keeps those exceptions across polls,
pushes, retries, and restarts. Ignore removes them. Retrying a PR that was never
explicitly included still requires a path match. Deletions and either side of
a rename count as touching a directory. An automatically excluded PR can become
eligible when a later push adds a matching change.

GitHub's file-list API stops at 3,000 files. A matching path in that capped list
is enough to include a PR after rechecking its revision. Without a match, the
refresh fails because the missing files could still affect eligibility.

The queue paginates GitHub's file list and verifies the base/head commits
before accepting a result. Results are cached for that commit pair and filter.
An unexpectedly incomplete file list or API failure marks the project stale and
holds its waiting work until a successful poll. After enabling or changing the filter,
automatically discovered waiting PRs must be checked against the new rule
before dispatch; explicitly included PRs retain their exception.
Already-running reviews may finish. Omit `include_paths` or use `[]` for
projects that do not need a directory filter.

If `gh` reports malformed JSON, the queue retries that same read once with a
temporary empty CLI cache. This bypasses damaged cached schema responses without
changing the shared cache, authentication, or discovery query. A failed retry
keeps the project stale until a later successful poll. The activity pane shows
the project and polling error, records recovery, and avoids repeating identical
errors. Press `g` to request an immediate poll.

## Accelerated demo

Run the production TUI against an isolated, deterministic synthetic trace:

```bash
./bin/review-queue --demo
./bin/review-queue --demo --demo-speed 1800
```

Demo mode does not read the real configuration or state database, call `gh`,
invoke a launcher, or create worktrees. It continuously replays PR arrivals,
pushes, a PR returning after author changes, a temporary GitHub outage, staged
review progress, successful reviews, one first-attempt test failure, and
wrapper-cap recycling. Both the waiting and active review tables show completed
passes as a count: `R3` means three successful review passes, and `·` means none.
An active fourth pass is shown as `R3 #4`.

The default clock runs at 300×. Press `1`, `2`, `3`, or `4` for 1×, 60×,
300×, or 1800×; `0` pauses only simulated time and `R` restarts the trace.
Dispatch pause remains independent: press Space to let PRs accumulate, adjust
their priorities, then press Space again to observe the new order. In demo
mode, `g` injects the next scheduled event immediately.

## Launcher protocol

Each project supplies an executable launcher. The queue never imports or
assumes a particular review implementation; it invokes these protocol-v1
commands instead:

```text
review-pr.sh queue protocol
review-pr.sh queue prepare <github-pr-url>
review-pr.sh queue run <github-pr-url>
review-pr.sh queue cleanup --check
review-pr.sh queue cleanup
```

`queue protocol` must print one JSON object with `version`, `repository`, and
`operations`. Version 1 requires `prepare`, `run`, `cleanup-check`, and
`cleanup`. `prepare` creates or refreshes the checkout and build environment at
the requested immutable head. `run` performs the project-owned review workflow.
Both commands run with the managed wrapper as their working directory and must
propagate termination to their children. Launchers configure and build one
configuration at a time within a job. The queue can run separate jobs concurrently.

The RocJITsu, IREE, and LLVM launchers share a per-user build lock at
`/tmp/peanut-review-build-$UID`, including when run directly. A review explicitly
unlocks when the build stage returns, including after failures, so later builds
can overlap with reviewer sessions. The ten-minute build budget starts after
lock acquisition and covers configure and compile across all presets. Lock
acquisition has a separate 30-minute deadline. To use a different lock directory, set
`REVIEW_BUILD_LOCK_DIR` to the same absolute path for the queue and direct launchers.

Launchers report their current phase using whole-line log markers:

```bash
echo '::group::Build'
echo '::group::Clang ASan/UBSan'
cmake --build --preset clang-23-asan-ubsan
echo '::endgroup::'
echo '::endgroup::'
```

Groups nest: this displays `Build › Clang ASan/UBSan` with elapsed time in the
current phase in selected-review details. The table shows the innermost phase
so long parent names do not hide the active step. The job's scheduling state
remains `preparing`, `running`, or
`cancelling`. Closing a group restores its parent's phase and original start
time. Each operation starts with an empty stack. Empty titles and unmatched end
markers are ignored. Titles support `%25`, `%0A`, and `%0D` escapes; whitespace
is normalized for display. Only these two group markers are interpreted.

Phase updates are parsed as output arrives and saved in SQLite. Group starts
appear in history, including phases that finish between UI refreshes. Press
`l` for the selected review's phase and launcher log. An end marker closes a
scope; the process exit code determines success. Leave the failing group open
on an error, and avoid emitting new groups from failure cleanup, so the failure
report retains the original phase. The RocJITsu launcher follows this rule.

The scripts own phase names, including SDK installation and compiler presets.
The reviewer/curator transition is emitted by peanut-review's `wait-all`
command, which knows when the reviewer wait finishes and curation starts.

The RocJITsu adapter maps protocol `prepare` and `cleanup` to the sibling
`worktree-scripts` commands `queue-setup` and `queue-cleanup`. The outer
`jakub-env` commit pins both nested repositories, so that adapter and lifecycle
contract must be deployed together.

RocJITsu reviews build with Clang by default (`default`,
`clang-23-asan-ubsan`, and `clang-23-tsan`). Set `CMAKE_PRESETS` to override
the build list explicitly.

The shared RocJITsu presets embed `CCACHE_BASEDIR` (the wrapper root) and
`CCACHE_NOHASHDIR=true` in the C and C++ compiler launchers. This keeps cache
keys independent of the wrapper path even for direct Ninja builds without
direnv or a build preset. Compiler options and source/header contents still
participate in cache keys.

Each RocJITsu review build collects its own ccache counters across configure and
compile. The launcher prints the hit rate in the job log and records it with the
PR head in a Peanut session note. Use
`peanut-review --session "$SESSION" notes --agent "Review build"` to see past runs
after their worktrees have been recycled.

The queue exports these variables for every operation:

- `REVIEW_QUEUE_PROTOCOL=1`
- `REVIEW_QUEUE_WRAPPER`: direct child of the configured wrapper root
- `REVIEW_QUEUE_ROOT`: configured wrapper root
- `REVIEW_QUEUE_OWNER_TOKEN`: random token also stored in
  `.review-queue.json` inside the wrapper
- `REVIEW_QUEUE_TARGET_HEAD`: full Git commit ID (`cleanup` during cleanup)
- `REVIEW_QUEUE_MANUAL_INCLUDE`: `1` for explicitly included PRs; `0` otherwise.
  Launchers must allow draft, closed, and merged PRs when this is `1`, while
  still checking the target head in both `prepare` and `run`.
- `REVIEW_QUEUE_RESULT`: path where `run` must atomically write its result JSON

A successful `run` exits zero and writes:

```json
{
  "protocol": 1,
  "repository": "OWNER/REPO",
  "pr": 123,
  "requested_head": "FULL_COMMIT_ID",
  "reviewed_head": "FULL_COMMIT_ID",
  "status": "succeeded"
}
```

The queue accepts success only when both commit IDs equal the head it scheduled.
On a nonzero exit, either `prepare` or `run` may write a failure result with
`protocol`, `repository`, `pr`, `requested_head`, `exit_code`, `status`, and
`error`. The queue verifies the job identity and exit code before using it.
Use `status: "ineligible"` for an automatically discovered PR that has merged,
closed, or become a draft; manually included PRs bypass those restrictions.
Use `status: "failed"` for an actual failure. `error` is a readable reason.
Without a matching failure result, the queue extracts diagnostics from the
operation's log and retains the launcher exit code. The TUI shows the reason
in selected-review details and history; press `l` for the full reason and the
last 500 log lines. Ineligible reviews appear as skipped.

`cleanup --check` must be read-only and print a JSON object containing a boolean
`safe`; `cleanup` may remove only the owned wrapper after validating its path,
marker, token, process state, and project-specific clean-worktree rules.

## Layout and themes

The interface is a fixed-height, single-column operations board with no sidebar
or screen-level scroll. Active and retained review slots stay above the
full-width priority queue; selected-item details and the three latest activity
events stay at the bottom. Queue rows have no state column: a yellow `…` beside
the review marker means the push quiet period is still active.

Textual's built-in Monokai, Catppuccin, Tokyo Night, Dracula, Nord, Gruvbox,
Solarized, and Atom One themes are available by name. The queue also registers
a `dark-plus` theme with `dark+` as an alias. Set the startup theme in the
configuration:

```toml
[ui]
theme = "catppuccin-mocha"
```

Use `--theme monokai` for a one-run override or press `t` to cycle Dark+,
Monokai, Catppuccin Mocha, and Tokyo Night.

## Controls

- Up/Down or `j`/`k`: select a PR.
- Left/Right: lower or raise the selected queued PR priority by ten and
  immediately rebalance the queue.
- Tab: switch between the review slots and queue.
- `p`: set project, author, and PR priorities exactly.
- `t`: cycle the preferred themes.
- Space: pause or resume dispatch.
- `m`: cycle active, manual, and paused modes.
- `r`: retry or enqueue the selected head.
- `x`: cancel the selected running review.
- `P`: pin or unpin its retained wrapper.
- `e`: recycle an idle wrapper after confirmation.
- `n`: include a PR, including drafts and closed or merged PRs, even when it does
  not match the project's GitHub filter. This persists across future pushes and
  also restores a previously ignored PR.
- `i`: permanently ignore the selected PR. Waiting work is removed and future
  pushed heads remain excluded; an already-running review is allowed to finish.
- `/`: filter, `g`: refresh, `?`: help, `q`: quit.

Demo-only controls are `1`–`4` for clock speed, `0` for clock pause, and `R`
to replay from the beginning.

## Development

```bash
uv sync --extra dev
uv run pytest
uv run ruff check .
```
