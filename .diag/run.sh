set -u
grep -m1 "model name" /proc/cpuinfo; nproc
bench() {
    python - "$@" <<'PY'
import os, subprocess, sys
before = os.times()
for _ in range(40):
    subprocess.run(sys.argv[1:], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
after = os.times()
cpu = (after.children_user - before.children_user) + (after.children_system - before.children_system)
print(f"{1000 * cpu / 40:6.1f} ms cpu each: {' '.join(sys.argv[1:])}")
PY
}
bench python -c pass
bench python -I -S -c pass
bench python bin/steward --version
bench python -I -S -c "import sys; sys.path.insert(0, 'tests'); import json, os, pathlib, subprocess"
bench git --version
bench git status --porcelain
bench sh -c true
bench tmux -V
python -X importtime bin/steward --version 2>&1 >/dev/null | sort -t'|' -k2 -n | tail -15
sudo apt-get install -y -qq acct >/dev/null 2>&1 || echo "no acct"
site=$(python -c 'import site; print(site.getsitepackages()[0])')
cp .diag/sitecustomize.py "$site/"
python -c pass; cat /tmp/pyacct.log; rm -f /tmp/pyacct.log
python .diag/procstat.py > "$RUNNER_TEMP/before.json"
sudo touch /var/log/pacct.416 && sudo accton /var/log/pacct.416
pytest --durations=10; status=$?
sudo accton off
python .diag/procstat.py "$RUNNER_TEMP/before.json"
rm "$site/sitecustomize.py"
echo "== sa by command (calls, real, cpu)"
sudo sa -a -i /var/log/pacct.416 | head -40
echo "== python by script"
python .diag/pysum.py /tmp/pyacct.log
exit "$status"
