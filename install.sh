#!/usr/bin/env bash
set -euo pipefail

REPO="${SCANBOX_REPO:-Spark5320/scanbox}"
INSTALL_DIR="${SCANBOX_DIR:-/opt/scanbox}"
SERVICE_NAME="scanbox"

if [[ $EUID -ne 0 ]]; then
  echo "Esegui come root (es. sudo bash install.sh)"
  exit 1
fi

if [[ ! "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo "Repository non valido: $REPO (formato atteso: owner/repo)"
  exit 1
fi

echo "==> [1/5] Installazione dipendenze di sistema..."
apt-get update -qq
apt-get install -y -qq curl tar python3 python3-pil python3-gpiod sane-utils libsane1 usbutils

echo "==> [2/5] Ricerca ultima release su github.com/${REPO}..."
API_REL="https://api.github.com/repos/${REPO}/releases/latest"
TAR_URL=""
VERSION=""

REL_JSON="$(curl -fsSL -H "User-Agent: ScanBox-Installer" "$API_REL" 2>/dev/null || true)"
if [[ -n "$REL_JSON" ]]; then
  VERSION="$(python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print(d.get("tag_name",""))' <<<"$REL_JSON" 2>/dev/null || true)"
  TAR_URL="$(python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print(d.get("tarball_url",""))' <<<"$REL_JSON" 2>/dev/null || true)"
fi

if [[ -z "$TAR_URL" ]]; then
  echo "    Nessuna release pubblicata: uso il branch predefinito del repository..."
  REPO_JSON="$(curl -fsSL -H "User-Agent: ScanBox-Installer" "https://api.github.com/repos/${REPO}")"
  DEF_BRANCH="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read()).get("default_branch","main"))' <<<"$REPO_JSON")"
  COMMIT_JSON="$(curl -fsSL -H "User-Agent: ScanBox-Installer" "https://api.github.com/repos/${REPO}/commits/${DEF_BRANCH}")"
  VERSION="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read()).get("sha","")[:7])' <<<"$COMMIT_JSON")"
  TAR_URL="https://api.github.com/repos/${REPO}/tarball/${DEF_BRANCH}"
fi

echo "==> [3/5] Download e verifica (${REPO} @ ${VERSION})..."
TMP_DIR="$(mktemp -d /tmp/scanbox-install.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

curl -fsSL -H "User-Agent: ScanBox-Installer" "$TAR_URL" -o "$TMP_DIR/src.tar.gz"
tar -xzf "$TMP_DIR/src.tar.gz" -C "$TMP_DIR"
SRC_DIR="$(find "$TMP_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)"

if [[ ! -f "$SRC_DIR/scanbox.py" ]]; then
  echo "Errore: scanbox.py non trovato nell'archivio scaricato."
  exit 1
fi

python3 -m py_compile "$SRC_DIR/scanbox.py"

echo "==> [4/5] Copia file in ${INSTALL_DIR} (preservando config.env, settings, stats e queue)..."
mkdir -p "$INSTALL_DIR/queue" "$INSTALL_DIR/locales"

cp "$SRC_DIR/scanbox.py" "$INSTALL_DIR/scanbox.py"
[[ -f "$SRC_DIR/config.env.example" ]] && cp "$SRC_DIR/config.env.example" "$INSTALL_DIR/config.env.example"
[[ -f "$SRC_DIR/scanbox.service" ]] && cp "$SRC_DIR/scanbox.service" "$INSTALL_DIR/scanbox.service"
[[ -f "$SRC_DIR/install.sh" ]] && cp "$SRC_DIR/install.sh" "$INSTALL_DIR/install.sh" && chmod +x "$INSTALL_DIR/install.sh"
if [[ -d "$SRC_DIR/locales" ]]; then
  cp -f "$SRC_DIR/locales/"*.json "$INSTALL_DIR/locales/" 2>/dev/null || true
fi

if [[ ! -f "$INSTALL_DIR/config.env" ]]; then
  if [[ -f "$INSTALL_DIR/config.env.example" ]]; then
    cp "$INSTALL_DIR/config.env.example" "$INSTALL_DIR/config.env"
  else
    printf 'PAPERLESS_URL=""\nPAPERLESS_TOKEN=""\n' > "$INSTALL_DIR/config.env"
  fi
  chmod 600 "$INSTALL_DIR/config.env"
fi

cat <<VEOF > "$INSTALL_DIR/version.json"
{
  "repo": "${REPO}",
  "version": "${VERSION}",
  "updated_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
VEOF

echo "==> [5/5] Configurazione e avvio servizio systemd..."
cp "$INSTALL_DIR/scanbox.service" "/etc/systemd/system/${SERVICE_NAME}.service"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null
systemctl restart "$SERVICE_NAME"

sleep 2
IP="$(hostname -I | awk '{print $1}')"
echo ""
echo "ScanBox installato/aggiornato (${REPO} @ ${VERSION})!"
echo "Stato servizio: $(systemctl is-active "$SERVICE_NAME" || true)"
echo "Web UI: http://${IP:-<IP_RASPBERRY>}/"
