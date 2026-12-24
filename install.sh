#!/usr/bin/env bash
set -euo pipefail

REPO="${SCANBOX_REPO:-Spark5320/scanbox}"
INSTALL_DIR="${SCANBOX_DIR:-/opt/scanbox}"
SERVICE_NAME="scanbox"
REQUIRED_PKGS=(curl tar python3 python3-pil sane-utils libsane1 usbutils)
APT_UPDATED=0

step() { echo -e "\n==> $1"; }
info() { echo "    $1"; }

apt_update_once() {
  if [[ "$APT_UPDATED" -eq 0 ]]; then
    export DEBIAN_FRONTEND=noninteractive
    info "Updating APT package index..."
    apt-get update
    APT_UPDATED=1
  fi
}

if [[ $EUID -ne 0 ]]; then
  echo "Error: please run as root (e.g. sudo bash install.sh)"
  exit 1
fi

if [[ ! "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo "Error: invalid repository '$REPO' (expected format: owner/repo)"
  exit 1
fi

echo "=========================================="
echo " ScanBox Installer / Updater"
echo " Repo: ${REPO}"
echo " Dir : ${INSTALL_DIR}"
echo "=========================================="

step "[1/5] Checking system dependencies..."
MISSING_PKGS=()
for pkg in "${REQUIRED_PKGS[@]}"; do
  if dpkg -s "$pkg" >/dev/null 2>&1; then
    info "[OK] $pkg"
  else
    info "[MISSING] $pkg"
    MISSING_PKGS+=("$pkg")
  fi
done

if (( ${#MISSING_PKGS[@]} > 0 )); then
  apt_update_once
  info "Installing missing packages: ${MISSING_PKGS[*]}"
  apt-get install -y --no-install-recommends "${MISSING_PKGS[@]}"
else
  info "All core APT packages are already installed."
fi

# Check Python gpiod v2 (optional for GPIO buttons)
if python3 -c "import gpiod; assert hasattr(gpiod, 'request_lines')" >/dev/null 2>&1; then
  info "[OK] python gpiod (v2)"
else
  info "[MISSING] python gpiod (v2) — attempting install..."
  apt_update_once
  if apt-cache show python3-libgpiod >/dev/null 2>&1; then
    info "Installing python3-libgpiod via APT..."
    apt-get install -y --no-install-recommends python3-libgpiod || true
  fi
  if ! python3 -c "import gpiod; assert hasattr(gpiod, 'request_lines')" >/dev/null 2>&1; then
    info "libgpiod v2 not provided by APT; trying pip (gpiod)..."
    if command -v pip3 >/dev/null 2>&1 || apt-get install -y --no-install-recommends python3-pip; then
      pip3 install --break-system-packages gpiod || info "Warning: gpiod v2 unavailable (physical GPIO buttons disabled; Web UI works normally)."
    fi
  fi
fi

step "[2/5] Querying GitHub (${REPO})..."
API_REL="https://api.github.com/repos/${REPO}/releases/latest"
TAR_URL=""
VERSION=""
SOURCE_KIND=""

info "Checking latest published release..."
REL_JSON="$(curl -fsSL -H "User-Agent: ScanBox-Installer" "$API_REL" 2>/dev/null || true)"
if [[ -n "$REL_JSON" ]]; then
  VERSION="$(python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print(d.get("tag_name",""))' <<<"$REL_JSON" 2>/dev/null || true)"
  TAR_URL="$(python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print(d.get("tarball_url",""))' <<<"$REL_JSON" 2>/dev/null || true)"
  SOURCE_KIND="release"
fi

if [[ -z "$TAR_URL" ]]; then
  info "No release found: querying default branch..."
  REPO_JSON="$(curl -fsSL -H "User-Agent: ScanBox-Installer" "https://api.github.com/repos/${REPO}")"
  DEF_BRANCH="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read()).get("default_branch","main"))' <<<"$REPO_JSON")"
  COMMIT_JSON="$(curl -fsSL -H "User-Agent: ScanBox-Installer" "https://api.github.com/repos/${REPO}/commits/${DEF_BRANCH}")"
  VERSION="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read()).get("sha","")[:7])' <<<"$COMMIT_JSON")"
  TAR_URL="https://api.github.com/repos/${REPO}/tarball/${DEF_BRANCH}"
  SOURCE_KIND="branch:${DEF_BRANCH}"
fi
info "Target found: ${REPO} @ ${VERSION} (${SOURCE_KIND})"

step "[3/5] Downloading and verifying archive..."
TMP_DIR="$(mktemp -d /tmp/scanbox-install.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

info "Downloading tarball from GitHub..."
curl -fL --progress-bar -H "User-Agent: ScanBox-Installer" "$TAR_URL" -o "$TMP_DIR/src.tar.gz"
SIZE_KB="$(du -k "$TMP_DIR/src.tar.gz" | awk '{print $1}')"
info "Archive downloaded (${SIZE_KB} KB). Extracting..."

tar -xzf "$TMP_DIR/src.tar.gz" -C "$TMP_DIR"
SRC_DIR="$(find "$TMP_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)"

if [[ ! -f "$SRC_DIR/scanbox.py" ]]; then
  echo "Error: scanbox.py not found in the downloaded archive."
  exit 1
fi

info "Verifying Python syntax (py_compile)..."
python3 -m py_compile "$SRC_DIR/scanbox.py"
info "Syntax check passed."

step "[4/5] Installing files into ${INSTALL_DIR}..."
mkdir -p "$INSTALL_DIR/queue" "$INSTALL_DIR/locales"

if [[ -f "$INSTALL_DIR/scanbox.py" ]]; then
  cp "$INSTALL_DIR/scanbox.py" "$INSTALL_DIR/scanbox.py.bak"
  info "Backup created: ${INSTALL_DIR}/scanbox.py.bak"
fi

cp "$SRC_DIR/scanbox.py" "$INSTALL_DIR/scanbox.py"
info "Updated: scanbox.py"

for fname in config.env.example scanbox.service install.sh; do
  if [[ -f "$SRC_DIR/$fname" ]]; then
    cp "$SRC_DIR/$fname" "$INSTALL_DIR/$fname"
    [[ "$fname" == "install.sh" ]] && chmod +x "$INSTALL_DIR/$fname"
    info "Updated: $fname"
  fi
done

if [[ -d "$SRC_DIR/locales" ]]; then
  LOC_COUNT=0
  for lf in "$SRC_DIR/locales/"*.json; do
    [[ -f "$lf" ]] || continue
    cp -f "$lf" "$INSTALL_DIR/locales/"
    LOC_COUNT=$((LOC_COUNT + 1))
  done
  info "Updated locales: ${LOC_COUNT} language file(s)"
fi

if [[ ! -f "$INSTALL_DIR/config.env" ]]; then
  if [[ -f "$INSTALL_DIR/config.env.example" ]]; then
    cp "$INSTALL_DIR/config.env.example" "$INSTALL_DIR/config.env"
  else
    printf 'PAPERLESS_URL=""\nPAPERLESS_TOKEN=""\n' > "$INSTALL_DIR/config.env"
  fi
  chmod 600 "$INSTALL_DIR/config.env"
  info "Created default config.env (chmod 600)"
else
  info "Preserved existing config.env, settings.json, stats.json, and queue/"
fi

cat <<VEOF > "$INSTALL_DIR/version.json"
{
  "repo": "${REPO}",
  "version": "${VERSION}",
  "source": "${SOURCE_KIND}",
  "updated_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
VEOF
info "Saved version metadata (${VERSION})"

step "[5/5] Configuring and starting systemd service..."
cp "$INSTALL_DIR/scanbox.service" "/etc/systemd/system/${SERVICE_NAME}.service"
info "Reloading systemd daemon..."
systemctl daemon-reload
info "Enabling ${SERVICE_NAME}.service at boot..."
systemctl enable "$SERVICE_NAME" >/dev/null
info "Restarting ${SERVICE_NAME}.service..."
systemctl restart "$SERVICE_NAME"

sleep 2
STATUS="$(systemctl is-active "$SERVICE_NAME" || true)"
IP="$(hostname -I | awk '{print $1}')"

echo ""
echo "=========================================="
echo " ScanBox ready! (${REPO} @ ${VERSION})"
echo " Service : ${STATUS}"
echo " Web UI  : http://${IP:-<RASPBERRY_PI_IP>}/"
echo "=========================================="
journalctl -u "$SERVICE_NAME" -n 5 --no-pager || true
