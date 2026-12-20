# Sourced by review launchers after acquiring their worktree lock.
acquire_review_build_lock() {
  local lock_dir="${REVIEW_BUILD_LOCK_DIR:-/tmp/peanut-review-build-$UID}"
  if [[ "$lock_dir" != /* ]]; then
    echo "REVIEW_BUILD_LOCK_DIR must be an absolute path: $lock_dir" >&2
    return 1
  fi
  if ! (umask 077; mkdir -p -- "$lock_dir"); then
    return 1
  fi
  if [[ ! -d "$lock_dir" || ! -O "$lock_dir" || -L "$lock_dir" ]]; then
    echo "review build lock directory must be owned by the current user and cannot be a symlink: $lock_dir" >&2
    return 1
  fi

  # Lock the directory inode directly. Build children inherit the descriptor so
  # an interrupted launcher cannot release the lock while they are still alive.
  echo "waiting for review build lock: $lock_dir"
  exec {REVIEW_BUILD_LOCK_FD}<"$lock_dir" || return
  flock --exclusive --wait 1800 --conflict-exit-code 124 "$REVIEW_BUILD_LOCK_FD" || {
    local status=$?
    echo "could not acquire review build lock (exit $status): $lock_dir" >&2
    exec {REVIEW_BUILD_LOCK_FD}<&-
    return "$status"
  }
  REVIEW_BUILD_DEADLINE=$((SECONDS + 600))
}

release_review_build_lock() {
  # The foreground build returned, so lingering helpers must no longer hold
  # the lock through their inherited copies of this descriptor.
  flock --unlock "$REVIEW_BUILD_LOCK_FD" || return
  exec {REVIEW_BUILD_LOCK_FD}<&-
}

run_review_build() {
  local status=0
  acquire_review_build_lock || return
  printf 'running:'
  printf ' %q' "$@"
  printf '\n'
  run_review_build_command "$@" || status=$?
  if ((status == 125)); then
    return "$status"
  fi
  release_review_build_lock || return
  return "$status"
}

run_review_build_command() {
  local remaining=$((REVIEW_BUILD_DEADLINE - SECONDS))
  if ((remaining <= 0)); then
    echo 'review build: ten-minute deadline reached' >&2
    return 124
  fi
  python3 "$AGENT_WORKSPACE_DIR/tools/review-queue/review_queue/job_supervisor.py" \
    --timeout-seconds "$remaining" --grace-seconds 0 --completion-grace-seconds 0 \
    --keep-fd "$REVIEW_BUILD_LOCK_FD" -- "$@"
}
