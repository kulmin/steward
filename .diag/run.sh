set -u
grep -m1 "model name" /proc/cpuinfo
git log -1 --format='branch at %H'
for n in 2 3 4; do
    began=$(date +%s)
    pytest -n "$n" --basetemp="$RUNNER_TEMP/bt-$n" -q -p no:cacheprovider -rfE > "$RUNNER_TEMP/out-$n.txt" 2>&1
    echo "PASS -n $n: exit $?, $(( $(date +%s) - began )) s wall"
    grep -v '^[.sFEx]*  *\[ *[0-9]*%\]$' "$RUNNER_TEMP/out-$n.txt" | tail -300
done
