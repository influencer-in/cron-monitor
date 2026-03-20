#!/usr/bin/env bash
# setup.sh — install cron-monitor on EC2
# Run once after unzipping:  bash setup.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "=== cron-monitor setup ==="

# --- Python check ---
PYTHON=$(command -v python3 || command -v python || true)
if [ -z "$PYTHON" ]; then
    echo "ERROR: python3 not found."
    echo "  Amazon Linux: sudo yum install -y python3"
    echo "  Ubuntu/Debian: sudo apt install -y python3 python3-venv"
    exit 1
fi
echo "Using Python: $($PYTHON --version)"

# --- Virtualenv (needs python3-venv on Ubuntu/Debian) ---
if [ ! -d ".venv" ]; then
    echo "Creating virtualenv..."
    if ! $PYTHON -m venv .venv 2>/tmp/cron-monitor-venv.err; then
        rm -rf .venv
        echo ""
        echo "ERROR: Could not create a virtualenv (ensurepip / venv module missing)."
        echo ""
        if grep -qi debian /etc/os-release 2>/dev/null || grep -qi ubuntu /etc/os-release 2>/dev/null; then
            PY_MINOR=$($PYTHON -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
            echo "On Ubuntu/Debian install the venv package, then run this script again:"
            echo ""
            echo "  sudo apt update"
            echo "  sudo apt install -y python${PY_MINOR}-venv"
            echo "  # or the generic meta-package:"
            echo "  sudo apt install -y python3-venv"
            echo ""
        else
            echo "Install a Python build that includes venv/ensurepip, then run this script again."
            cat /tmp/cron-monitor-venv.err 2>/dev/null || true
            echo ""
        fi
        exit 1
    fi
    rm -f /tmp/cron-monitor-venv.err
fi
source .venv/bin/activate
echo "Installing dependencies..."
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt
echo "Dependencies installed."

# --- DB initialisation ---
echo "Initialising SQLite database..."
python -c "import db; db.init_db(); print('  DB ready at', __import__('config').DB_PATH)"

# --- Config check ---
echo ""
echo "=== Configuration check ==="
python -c "
import config
ecs_ok = bool((config.ECS_CLUSTER or '').strip())
if not ecs_ok:
    print('  REQUIRED: set ECS_CLUSTER in config.py or env CRON_MONITOR_ECS_CLUSTER')
opt = []
if not config.RDS_CLUSTER_ID:
    opt.append('RDS_CLUSTER_ID')
if not config.PI_RESOURCE_ID:
    opt.append('PI_RESOURCE_ID')
if ecs_ok and opt:
    print('  Optional (for full metrics): set', ', '.join(opt), '— run  python discover.py')
elif ecs_ok and not opt:
    print('  ECS cluster + RDS/PI identifiers are set.')
elif opt:
    print('  After ECS_CLUSTER: set optional', ', '.join(opt), '— see discover.py')
"

echo ""
echo "=== Next steps ==="
echo "  1. Edit config.py: ECS_CLUSTER (required), AWS_REGION, RDS_CLUSTER_ID, PI_RESOURCE_ID"
echo "  2. Run  python discover.py         to list ECS/RDS/PI values"
echo "  3. Test:  source .venv/bin/activate && python monitor.py"
echo "  4. Daemonise (see monitor.service):"
echo "       sudo cp monitor.service /etc/systemd/system/"
echo "       sudo systemctl daemon-reload"
echo "       sudo systemctl enable --now cron-monitor"
echo "       sudo journalctl -u cron-monitor -f"
