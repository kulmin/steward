set -u
grep -m1 "model name" /proc/cpuinfo
site=$(python -c 'import site; print(site.getsitepackages()[0])')
mkdir -p /tmp/prof416
cp .diag/sitecustomize.py "$site/"
pytest tests/test_orca_lanes.py "tests/test_lanes.py::test_a_lane_stopped_with_unpushed_commits_resumes_on_its_pr_branch_and_then_retires" -q -p no:randomly; status=$?
rm "$site/sitecustomize.py"
python .diag/pysum.py /tmp/prof416 2>&1 | grep -v "/tmp/prof416/" | sed 's|/opt/hostedtoolcache/Python/3.11.18/x64/lib/python3.11/||; s|/home/runner/work/steward/steward/||'
exit "$status"
