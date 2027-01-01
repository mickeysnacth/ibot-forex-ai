#!/data/data/com.termux/files/usr/bin/sh
# iBOT FOREX AI - one-shot installer for the Termux app (Android).
#
# Run INSIDE Termux (F-Droid build):   bash termux-setup.sh
# What it does:
#   1. installs proot-distro + git in Termux
#   2. installs an Ubuntu rootfs (proot, no root needed)
#   3. installs python3 + the app's Python dependencies inside Ubuntu
#   4. clones https://github.com/mickeysnacth/ibot-forex-ai and prepares .venv
#   5. creates ~/start-ibot.sh (wake-lock + start server on port 8000)
#
# Afterwards:  ~/start-ibot.sh     (keep Termux running; open the iBOT Android app)
set -eu

REPO_URL="${REPO_URL:-https://github.com/mickeysnacth/ibot-forex-ai.git}"
APP_DIR="${APP_DIR:-/root/ibot-forex-ai}"
TERMUX_HOME="${HOME:-/data/data/com.termux/files/home}"
TMP_ROOT="${TMPDIR:-$PREFIX/tmp}"
mkdir -p "$TMP_ROOT"
INNER="$TMP_ROOT/ibot-termux-inner.sh"

echo "[1/5] Installing Termux packages (proot-distro, git)..."
pkg update -y >/dev/null 2>&1 || true
pkg install -y proot-distro git >/dev/null

echo "[2/5] Installing Ubuntu rootfs (skipped if already installed)..."
if [ ! -d "$PREFIX/var/lib/proot-distro/installed-rootfs/ubuntu" ]; then
  proot-distro install ubuntu
fi

echo "[3/5] Writing installer script..."
cat > "$INNER" <<'INNER_EOF'
set -eu
export DEBIAN_FRONTEND=noninteractive
echo "[ubuntu] apt-get update + python3/git..."
apt-get update -y >/dev/null
apt-get install -y --no-install-recommends python3 python3-venv python3-pip git ca-certificates >/dev/null

REPO_URL="__REPO_URL__"
APP_DIR="__APP_DIR__"
if [ ! -d "$APP_DIR/.git" ]; then
  echo "[ubuntu] cloning $REPO_URL ..."
  git clone --depth 1 "$REPO_URL" "$APP_DIR"
else
  echo "[ubuntu] updating existing checkout..."
  git -C "$APP_DIR" pull --ff-only || true
fi

cd "$APP_DIR"
if [ ! -x .venv/bin/python ]; then
  echo "[ubuntu] creating virtualenv + installing requirements..."
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip >/dev/null
  .venv/bin/python -m pip install -r backend/requirements.txt
fi

echo "[ubuntu] verifying imports..."
(cd backend && "$APP_DIR/.venv/bin/python" - <<'PY'
import fastapi, uvicorn, sqlalchemy, pydantic, numpy, joblib, jwt, httpx  # noqa: F401
from app.config import settings  # noqa: F401
print("imports OK; data_dir=", settings.data_dir, "models_dir=", settings.models_dir)
PY
)

if [ ! -f frontend/dist/index.html ]; then
  echo "[ubuntu] WARNING: frontend/dist/index.html missing (API only)." >&2
else
  echo "[ubuntu] frontend build present."
fi
echo "[ubuntu] setup complete."
INNER_EOF

# substitute placeholders safely (escape & and \ for sed)
sed_escape() { printf '%s' "$1" | sed 's/[\\&|]/\\&/g'; }
sed -i "s|__REPO_URL__|$(sed_escape "$REPO_URL")|; s|__APP_DIR__|$(sed_escape "$APP_DIR")|" "$INNER"

chmod +x "$INNER"
echo "[4/5] Running installer inside Ubuntu..."
proot-distro login ubuntu --shared-tmp -- bash "$INNER"

START="$TERMUX_HOME/start-ibot.sh"
cat > "$START" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
# Start iBOT FOREX AI from the Ubuntu proot. Keep Termux open / in notification.
set -eu
PORT="\${PORT:-8000}"
termux-wake-lock || true
echo "Starting iBOT FOREX AI on http://127.0.0.1:\$PORT (Ctrl+C to stop; closing Termux stops it)"
exec proot-distro login ubuntu -- env PORT="\$PORT" bash -lc 'cd "$APP_DIR" && git pull --ff-only >/dev/null 2>&1 || true; exec sh run.sh'
EOF
chmod +x "$START"

echo "[5/5] Done."
echo
echo "Start the server with:   $START"
echo "Then open the iBOT Android app (default server http://127.0.0.1:8000)."
echo "Tips:"
echo "  - Stop any other iBOT server on port 8000 first (AndCode/run.sh)."
echo "  - Disable Android battery optimization for Termux and keep the wake-lock notification."
echo "  - Use PORT=8001 $START if 8000 is taken (then set Server in the app to http://127.0.0.1:8001)."
