#!/bin/bash
# Pull the latest code from GitHub; if the tests pass, install it and restart the
# services. Run every 10 minutes by btc5m-update.timer. Paper trading only: nothing
# here can place an order.
set -uo pipefail
cd /root/btc5m || exit 1

git fetch -q origin main || { echo "fetch failed"; exit 1; }
old=$(git rev-parse HEAD)
new=$(git rev-parse origin/main)
if [ "$old" = "$new" ]; then
    exit 0
fi

echo "update: $(git log --oneline -1 "$new" | cut -c1-80)"
git merge -q --ff-only origin/main || { echo "not a fast-forward; leaving the checkout alone"; exit 1; }

if ! nice .venv/bin/python -m pytest -q -p no:cacheprovider > /tmp/btc5m-update-tests.log 2>&1; then
    echo "tests failed; rolling back to $old"
    tail -20 /tmp/btc5m-update-tests.log
    git reset -q --hard "$old"
    exit 1
fi
tail -1 /tmp/btc5m-update-tests.log

bash deploy/apply.sh restart
