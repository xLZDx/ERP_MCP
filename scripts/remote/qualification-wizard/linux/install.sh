#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WIZARD=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)/qualification_wizard.py
PYTHON=${PYTHON:-python3}
STATE_DIR=${ERP_MCP_WIZARD_STATE_DIR:-"$HOME/.erp_mcp/qualification"}

confirm() {
  printf '%s [y/N]: ' "$1"
  IFS= read -r answer
  case "$answer" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}

need_ubuntu_noble() {
  if [ ! -r /etc/os-release ]; then
    echo "Automatic prerequisite setup is supported only on Ubuntu 24.04 LTS (Noble)." >&2
    exit 2
  fi
  . /etc/os-release
  if [ "${ID:-}" != ubuntu ] || [ "${VERSION_CODENAME:-}" != noble ]; then
    echo "Automatic prerequisite setup supports Ubuntu 24.04 LTS (Noble) only. Existing Python/Docker installations may still be used on other Linux distributions." >&2
    exit 2
  fi
}

run_sudo() {
  if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi
}

python_ready=false
if command -v "$PYTHON" >/dev/null 2>&1 && "$PYTHON" -c 'import sys; raise SystemExit(sys.version_info < (3, 12))'; then
  python_ready=true
fi
if [ "$python_ready" != true ]; then
  need_ubuntu_noble
  if ! confirm "Install Python 3.12 from Ubuntu packages?"; then
    echo "Python is required. Install it and rerun this package." >&2
    exit 2
  fi
  run_sudo apt-get update
  run_sudo apt-get install -y python3.12
  PYTHON=python3.12
fi

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  need_ubuntu_noble
  for package in docker.io docker-compose docker-compose-v2 docker-doc docker-buildx podman-docker containerd runc; do
    if dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q 'install ok installed'; then
      echo "Conflicting package $package is installed. This wizard will not remove or replace it; resolve it manually, then rerun." >&2
      exit 2
    fi
  done
  echo "Docker Engine installation changes system packages. The installer will not remove existing container packages or add your user to the privileged docker group."
  if ! confirm "Install Docker Engine and Compose from Docker's signed Ubuntu repository?"; then
    echo "Docker Engine and Compose are required. Install them and rerun this package." >&2
    exit 2
  fi
  run_sudo apt-get update
  run_sudo apt-get install -y ca-certificates curl
  run_sudo install -m 0755 -d /etc/apt/keyrings
  run_sudo sh -c 'curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc && chmod a+r /etc/apt/keyrings/docker.asc'
  run_sudo sh -c 'printf "Types: deb\nURIs: https://download.docker.com/linux/ubuntu\nSuites: noble\nComponents: stable\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/docker.asc\n" "$(dpkg --print-architecture)" > /etc/apt/sources.list.d/docker.sources'
  run_sudo apt-get update
  run_sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  run_sudo systemctl enable --now docker
fi
exec "$PYTHON" "$WIZARD" --state-dir "$STATE_DIR" "$@"
