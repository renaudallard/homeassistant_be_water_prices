#!/usr/bin/env bash
# Run every check a push must pass against a snapshot of HEAD.
#
# The checks run in a throwaway git worktree of HEAD, so editing the real
# tree while they run cannot reach them, and what is verified is exactly
# what a push would publish: commits, never uncommitted work. Commit first,
# then gate.
#
# The quick checks start at once beside pytest, one core each. pytest runs
# on one core, as test.yml runs it: spread over a Raspberry Pi's cores, the
# Pidpa card renders ran past the 30 second test timeout. The two mypy runs
# keep a cache each under tmp/ in the main checkout, which outlives the
# worktree.
#
# The interpreter is GATE_PYTHON, else .venv/bin/python in the checkout:
# any with requirements-dev.txt installed. The integration's own
# requirements are brought to the newest the manifest allows before the
# checks start, and the suite runs on them and again on their floor, kept
# in tmp/floor, as test.yml's jobs do (scripts/gate_pytest.sh). The
# workflow linter runs when an actionlint binary sits at tmp/actionlint.
#
# When GATE_REMOTE names a host that answers, pytest runs there instead, on
# the same snapshot shipped with git archive, while the rest runs here. The
# remote needs a venv at ~/water_gate/.venv with pip, refreshed with
# scripts/install_dev.sh whenever requirements-dev.txt or that script moves,
# and keeps the floor in ~/water_gate/floor. A
# remote that cannot be reached, or drops mid-run, costs a local pytest,
# never a gate result.
#
# pytest is given PYTEST_LIMIT seconds, on the remote host by a timeout run
# there, so a hung suite is stopped where it runs and fails the gate rather
# than holding it for good.
#
# Usage: scripts/gate.sh [pytest args...]
#   scripts/gate.sh                      the whole suite, as test.yml runs it
#   scripts/gate.sh tests/test_pidpa.py  one file, for a quick pass
set -u

ROOT=$(git rev-parse --show-toplevel) || exit 1
cd "$ROOT" || exit 1
PYTHON=${GATE_PYTHON:-$ROOT/.venv/bin/python}
ACTIONLINT="$ROOT/tmp/actionlint"
# HEAD read once, so the worktree and the remote snapshot name the same
# commit even if another one lands while the gate starts.
FULL_SHA=$(git rev-parse HEAD) || exit 1
SHA=$(git rev-parse --short "$FULL_SHA")
WORKTREE="$ROOT/tmp/gate/$SHA.$$"
LOGS="$ROOT/tmp/gate/$SHA.$$.logs"
REMOTE=${GATE_REMOTE-}
REMOTE_DIR="water_gate/gate-$SHA.$$"
# The keepalive notices a remote that went away without closing the
# connection within about 15 s, so the local fallback starts.
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=5
  -o ServerAliveCountMax=3)
# The suite's two runs take up to twenty minutes on one core of a Raspberry
# Pi: more than twice that is a hang, not a slow run. A test that hangs in
# its teardown outlives its own pytest timeout. KILL follows TERM after 30 s.
PYTEST_LIMIT=2700
BOUND=(timeout -k 30 "$PYTEST_LIMIT")
shipped=""

[ -x "$PYTHON" ] || { echo "no interpreter at $PYTHON; set GATE_PYTHON" >&2; exit 1; }

cleanup() {
  cd "$ROOT" || return
  git worktree remove --force "$WORKTREE" >/dev/null 2>&1
  rm -rf "$LOGS"
  [ -n "$shipped" ] && "${SSH[@]}" "$REMOTE" "rm -rf $REMOTE_DIR" >/dev/null 2>&1
}
# An interrupt stops the checks before the worktree goes. They run in the
# background of a script, so they ignore SIGINT and would go on in a
# deleted directory while the script waited on them.
stop() {
  local pid
  for pid in ${pids[@]+"${pids[@]}"}; do
    pkill -TERM -P "$pid" 2>/dev/null
    kill -TERM "$pid" 2>/dev/null
  done
  exit "$1"
}
trap cleanup EXIT
trap 'stop 130' INT
trap 'stop 143' TERM

mkdir -p "$LOGS"
git worktree add --detach --quiet "$WORKTREE" "$FULL_SHA" || exit 1
echo "gating $SHA in $WORKTREE"
echo

names=()
pids=()
# Start one check in the background, its output in LOGS under its position.
start() {
  local n=${#names[@]}
  names+=("$1")
  shift
  ( cd "$WORKTREE" && "$@" ) > "$LOGS/$n.log" 2>&1 &
  pids+=($!)
}

# Ship the snapshot and bring the remote venv in step with the pins; the
# integration's own requirements are installed by gate_pytest.sh. Any
# failure leaves pytest local.
remote_ready() {
  [ -n "$REMOTE" ] || return 1
  "${SSH[@]}" "$REMOTE" "test -x water_gate/.venv/bin/python" 2>/dev/null || return 1
  git archive "$FULL_SHA" |
    "${SSH[@]}" "$REMOTE" "mkdir -p $REMOTE_DIR && tar -xf - -C $REMOTE_DIR" ||
    return 1
  shipped=1
  local want have
  want=$(cat "$WORKTREE/requirements-dev.txt" "$WORKTREE/scripts/install_dev.sh" |
    sha256sum | cut -d' ' -f1)
  have=$("${SSH[@]}" "$REMOTE" "cat water_gate/.venv/requirements.sha256" 2>/dev/null)
  [ "$want" = "$have" ] && return 0
  echo "refreshing the $REMOTE venv from requirements-dev.txt"
  "${SSH[@]}" "$REMOTE" "cd $REMOTE_DIR &&
    scripts/install_dev.sh ../.venv/bin/python -q &&
    echo $want > ../.venv/requirements.sha256"
}

# The integration's requirements as a new installation gets them, here too:
# the type checks below read their types.
( cd "$WORKTREE" && scripts/install_requirements.sh newest "$PYTHON" --quiet ) ||
  { echo "could not install the newest requirements" >&2; exit 1; }
echo

# The suite on the newest requirements and on their floor
# (scripts/gate_pytest.sh), the floor kept beside the venv.
PYTEST_ARGS=("${@:-tests/}")
FLOOR="$ROOT/tmp/floor"
if remote_ready; then
  where="$REMOTE"
  start "pytest (on $REMOTE)" "${SSH[@]}" -n "$REMOTE" \
    "cd $REMOTE_DIR && exec ${BOUND[*]} scripts/gate_pytest.sh ../.venv/bin/python ../floor $(printf '%q ' "${PYTEST_ARGS[@]}")-q"
else
  where=local
  start "pytest" "${BOUND[@]}" scripts/gate_pytest.sh "$PYTHON" "$FLOOR" "${PYTEST_ARGS[@]}" -q
fi
echo "pytest runs on $where"
echo
start "ruff check" "$PYTHON" -m ruff check .
start "ruff format" "$PYTHON" -m ruff format --check .
start "mypy strict" "$PYTHON" -m mypy --cache-dir "$ROOT/tmp/mypy_strict" \
  --strict custom_components/be_water_prices
start "mypy scripts" "$PYTHON" -m mypy --cache-dir "$ROOT/tmp/mypy_scripts" \
  --strict scripts
if [ -x "$ACTIONLINT" ]; then
  # Globbed, so a workflow added later cannot slip past by not being named.
  start "actionlint" bash -c "\"$ACTIONLINT\" .github/workflows/*.yml"
else
  echo "== actionlint"
  echo "   skipped: no binary at $ACTIONLINT"
  echo
fi

failed=""
# pytest started first and is reported last, after the quick checks.
order=("${!names[@]}")
order=("${order[@]:1}" 0)
for n in "${order[@]}"; do
  wait "${pids[$n]}"
  rc=$?
  name=${names[$n]}
  if [ "$rc" -eq 255 ] && [ "$where" != local ] && [ "$n" -eq 0 ]; then
    # ssh's own failure, not the suite's: rerun it here.
    echo "== $name"
    cat "$LOGS/$n.log"
    echo "   lost $REMOTE, rerunning pytest locally"
    name="pytest"
    ( cd "$WORKTREE" && "${BOUND[@]}" scripts/gate_pytest.sh "$PYTHON" "$FLOOR" "${PYTEST_ARGS[@]}" -q ) > "$LOGS/$n.log" 2>&1
    rc=$?
  fi
  echo "== $name"
  cat "$LOGS/$n.log"
  if [ "$n" -eq 0 ] && { [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; }; then
    echo "   stopped after $PYTEST_LIMIT s: pytest hung or ran far too long"
  fi
  if [ "$rc" -eq 0 ]; then
    echo "   ok"
  else
    echo "   FAILED"
    failed="$failed ${name// /-}"
  fi
  echo
done
if [ -n "$failed" ]; then
  echo "GATE FAILED:$failed"
  exit 1
fi
echo "gate passed on $SHA"
