#!/data/data/com.termux/files/usr/bin/sh
# iBOT FOREX AI - one-shot installer for the Termux app (Android).
#
# Run INSIDE Termux (F-Droid build):   bash termux-setup.sh
# What it does:
#   1. installs proot-distro, proot + git in Termux
#   2. installs an Ubuntu rootfs (Docker image pulled by proot-distro)
#   3. installs python3 + the app's Python dependencies inside Ubuntu
#   4. clones https://github.com/mickeysnacth/ibot-forex-ai and prepares .venv
#   5. creates ~/start-ibot.sh (wake-lock + start server on port 8000)
#
# It starts Ubuntu with plain `proot` instead of `proot-distro login` so it
# works even if proot-distro's own login-shell check rejects the rootfs.
#
# Afterwards:  ~/start-ibot.sh     (keep Termux running; open the iBOT Android app)
set -eu

REPO_URL="${REPO_URL:-https://github.com/mickeysnacth/ibot-forex-ai.git}"
APP_DIR="${APP_DIR:-/root/ibot-forex-ai}"
TERMUX_HOME="${HOME:-/data/data/com.termux/files/home}"
TMP_ROOT="${TMPDIR:-$PREFIX/tmp}"
mkdir -p "$TMP_ROOT"
INNER="$TMP_ROOT/ibot-termux-inner.sh"
PD_BASE="$PREFIX/var/lib/proot-distro"

echo "[1/6] Installing Termux packages (proot-distro, proot, git)..."
pkg update -y >/dev/null 2>&1 || true
pkg install -y proot-distro proot git >/dev/null

find_rootfs() {
  for d in "$PD_BASE/containers/ubuntu/rootfs" "$PD_BASE/installed-rootfs/ubuntu"; do
    if [ -x "$d/bin/sh" ] || [ -x "$d/usr/bin/sh" ]; then
      printf '%s\n' "$d"
      return 0
    fi
  done
  return 1
}

ROOTFS="$(find_rootfs 2>/dev/null || true)"
if [ -z "$ROOTFS" ]; then
  echo "[2/6] Ubuntu rootfs missing or incomplete - installing fresh..."
  rm -rf "$PD_BASE/containers/ubuntu" "$PD_BASE/installed-rootfs/ubuntu"
  proot-distro install ubuntu
  ROOTFS="$(find_rootfs 2>/dev/null || true)"
fi
if [ -z "$ROOTFS" ]; then
  echo "ERROR: Ubuntu rootfs still not usable after install." >&2
  echo "proot-distro version: $(proot-distro --version 2>&1 || true)" >&2
  ls -la "$PD_BASE" "$PD_BASE/containers" 2>&1 | head -40 >&2
  exit 1
fi
echo "[2/6] Using Ubuntu rootfs: $ROOTFS"

# make sure the bind targets exist and DNS works inside the rootfs
mkdir -p "$ROOTFS/proc" "$ROOTFS/sys" "$ROOTFS/dev" "$ROOTFS/tmp" "$ROOTFS/root" || true
if [ -s "$PREFIX/etc/resolv.conf" ]; then
  cat "$PREFIX/etc/resolv.conf" > "$ROOTFS/etc/resolv.conf" 2>/dev/null || true
fi
if ! grep -q "nameserver" "$ROOTFS/etc/resolv.conf" 2>/dev/null; then
  printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$ROOTFS/etc/resolv.conf" 2>/dev/null || true
fi

echo "[3/6] Writing installer script..."
cat > "$INNER" <<'INNER_EOF'
set -eu
export DEBIAN_FRONTEND=noninteractive
echo "[ubuntu] apt-get update + python3/git..."
apt-get update -y || { apt-get update -y; }
apt-get install -y --no-install-recommends python3 python3-venv python3-pip git ca-certificates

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
  echo "[ubuntu] creating virtualenv + installing requirements (this takes a few minutes)..."
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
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

sed_escape() { printf '%s' "$1" | sed 's/[\\&|]/\\&/g'; }
sed -i "s|__REPO_URL__|$(sed_escape "$REPO_URL")|; s|__APP_DIR__|$(sed_escape "$APP_DIR")|" "$INNER"

echo "[4/6] Running installer inside Ubuntu (plain proot)..."
proot --link2symlink -0 \
  -r "$ROOTFS" \
  -b /dev -b /proc -b /sys \
  -b "$TMP_ROOT:/tmp" \
  -w /root \
  /usr/bin/env -i \
  HOME=/root USER=root LOGNAME=root LANG=C.UTF-8 \
  TERM="${TERM:-xterm-256color}" \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  /bin/sh /tmp/ibot-termux-inner.sh

echo "[5/6] Creating start script..."
START="$TERMUX_HOME/start-ibot.sh"
cat > "$START" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
# Start iBOT FOREX AI from the Ubuntu proot. Keep Termux open / in notification.
set -eu
PORT="\${PORT:-8000}"
ROOTFS="$ROOTFS"
TMP_ROOT="\${TMPDIR:-\$PREFIX/tmp}"
mkdir -p "\$TMP_ROOT"
termux-wake-lock || true
[ -s "\$ROOTFS/etc/resolv.conf" ] || printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "\$ROOTFS/etc/resolv.conf" 2>/dev/null || true
echo "Starting iBOT FOREX AI on http://127.0.0.1:\$PORT (Ctrl+C stops it; closing Termux stops it)"
exec proot --link2symlink -0 \
  -r "\$ROOTFS" \
  -b /dev -b /proc -b /sys \
  -b "\$TMP_ROOT:/tmp" \
  -w /root \
  /usr/bin/env -i \
  HOME=/root USER=root LOGNAME=root LANG=C.UTF-8 \
  TERM="\${TERM:-xterm-256color}" PORT="\$PORT" \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  /bin/sh -c 'cd "$APP_DIR" && (git pull --ff-only >/dev/null 2>&1 || true); exec sh run.sh'
EOF
chmod +x "$START"

echo "[6/6] Done."
echo
echo "Start the server with:   $START"
echo "Then open the iBOT Android app (default server http://127.0.0.1:8000)."
echo "Tips:"
echo "  - Stop any other iBOT server on port 8000 first (AndCode/run.sh)."
echo "  - Disable Android battery optimization for Termux and keep the wake-lock notification."
echo "  - Use PORT=8001 $START if 8000 is taken (then set Server in the app to http://127.0.0.1:8001)."
echo "  - If something fails, run this script again; it reuses what is already installed."
