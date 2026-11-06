set -u
grep -m1 "model name" /proc/cpuinfo
pip install -q py-spy
sudo env "PATH=$PATH" "LD_LIBRARY_PATH=${LD_LIBRARY_PATH:-}" "$(command -v py-spy)" record --subprocesses --rate 200 --format raw --output "$RUNNER_TEMP/spy.txt" -- sudo -u "$USER" env "PATH=$PATH" "HOME=$HOME" "LD_LIBRARY_PATH=${LD_LIBRARY_PATH:-}" pytest tests/test_orca_lanes.py "tests/test_lanes.py::test_what_git_reads_made_unreadable_refuses_with_a_remedy_that_keeps_the_lane" -q >"$RUNNER_TEMP/pytest.out" 2>&1; status=$?
tail -5 "$RUNNER_TEMP/pytest.out"
python .diag/pysum.py "$RUNNER_TEMP/spy.txt" | sed 's|/opt/hostedtoolcache/Python/3.11.18/x64/lib/python3.11/||g; s|/home/runner/work/steward/steward/||g'
exit "$status"
