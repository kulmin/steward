# DIAGNOSTIC (#441), removed before merge: main and this branch on one runner.
set -u
grep -m1 "model name" /proc/cpuinfo
git fetch -q --depth 1 origin main
git worktree add -q "$RUNNER_TEMP/main" FETCH_HEAD
busy() { awk '/^cpu /{print $2+$3+$4+$7+$8, $5+$6}' /proc/stat; }
for tree in main branch main branch; do
  dir=$PWD
  [ "$tree" = main ] && dir=$RUNNER_TEMP/main
  python - "$dir" "$tree" <<'PY'
import resource, subprocess, sys
dir, tree = sys.argv[1], sys.argv[2]
for cmd in (["python", "-c", "pass"], [f"{dir}/bin/steward", "--version"]):
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    for _ in range(40):
        subprocess.run(cmd, capture_output=True, check=True)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime) / 40 * 1000
    print(f"{tree} {cmd[-1]}: {cpu:.1f} ms CPU each")
PY
done
for tree in main branch; do
  dir=$PWD
  [ "$tree" = main ] && dir=$RUNNER_TEMP/main
  set -- $(busy)
  start=$(date +%s.%N)
  (cd "$dir" && pytest -n 3 -q -p no:cacheprovider tests/test_lanes.py > "$RUNNER_TEMP/$tree.txt" 2>&1)
  status=$?
  end=$(date +%s.%N)
  b0=$1 i0=$2
  set -- $(busy)
  echo "$tree test_lanes: exit $status, $(tail -n 1 "$RUNNER_TEMP/$tree.txt")"
  awk -v w0="$start" -v w1="$end" -v b0="$b0" -v b1="$1" -v i0="$i0" -v i1="$2" -v t="$tree" 'BEGIN {
    hz = 100; busy = (b1 - b0) / hz; idle = (i1 - i0) / hz
    printf "%s: wall %.1f s, CPU busy %.1f s, idle %.1f s, busy %.0f%%\n", t, w1 - w0, busy, idle, 100 * busy / (busy + idle) }'
  grep -E "^(FAILED|ERROR)" "$RUNNER_TEMP/$tree.txt" | head -5
done
