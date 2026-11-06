set -u
grep -m1 "model name" /proc/cpuinfo
branch=$PWD main="$RUNNER_TEMP/main"
git fetch -q --depth 1 origin main && git worktree add -q "$main" FETCH_HEAD
git -C "$main" log -1 --format='main at %H'
git log -1 --format='branch at %H'
pass() {  # name, tree, workers
    began=$(date +%s)
    (cd "$2" && pytest -n "$3" --basetemp="$RUNNER_TEMP/bt-$1" -q -p no:cacheprovider 2>&1 | tail -1)
    echo "PASS $1: $(( $(date +%s) - began )) s wall (tree $2, -n $3)"
}
pass main-n2 "$main" 2
pass branch-n2 "$branch" 2
pass branch-n3 "$branch" 3
rows='tests/test_orca_lanes.py tests/test_lanes.py::test_what_git_reads_made_unreadable_refuses_with_a_remedy_that_keeps_the_lane'
for tree in "$main" "$branch"; do
    [ "$tree" = "$main" ] && mkdir -p "$main/.diag" && cp .diag/diag416.py "$main/.diag/"
    python .diag/hook.py "$tree"
    rm -f /tmp/diag416.log
    echo "===== per-command own CPU: $tree"
    (cd "$tree" && pytest $rows -q -n 2 --basetemp="$RUNNER_TEMP/bt-hook" -p no:cacheprovider 2>&1 | tail -1)
    python .diag/pysum.py /tmp/diag416.log | head -8
done
