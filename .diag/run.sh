set -u
grep -m1 "model name" /proc/cpuinfo
rows='tests/test_orca_lanes.py tests/test_lanes.py::test_what_git_reads_made_unreadable_refuses_with_a_remedy_that_keeps_the_lane'
cp steward/events.py "$RUNNER_TEMP/events.branch"
git show origin/main:steward/events.py > steward/events.py 2>/dev/null || git show HEAD~1:steward/events.py > steward/events.py
for pass in main branch; do
    [ "$pass" = branch ] && cp "$RUNNER_TEMP/events.branch" steward/events.py
    rm -f /tmp/diag416.log
    echo "===== pass $pass: $(git diff --stat steward/events.py | tail -1)"
    pytest $rows -q -n 2 2>&1 | tail -2
    python .diag/pysum.py /tmp/diag416.log
done
