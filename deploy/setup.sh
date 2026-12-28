#!/bin/bash
# Sets up a public CoMind demo on a new Ubuntu 24.04 server that is used for nothing else.
# Run it from the copy in /opt/comind, and again after every update:  sudo bash deploy/setup.sh forum.example.com
set -euo pipefail

address=${1:-}
[[ $address =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]] || { echo "Usage: sudo bash deploy/setup.sh <web address, without https://>"; exit 1; }
[[ $EUID == 0 ]] || { echo "Run this with sudo"; exit 1; }
cd "$(dirname "$0")/.."
[[ $PWD == /opt/comind ]] || { echo "Put the code in /opt/comind first"; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq docker.io caddy python3-venv
systemctl enable --now docker
docker pull -q python:3.12-slim

id comind &>/dev/null || useradd --system --groups docker --home-dir /nonexistent --shell /usr/sbin/nologin comind
[[ -x .venv/bin/pip ]] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt

sed "s/ADDRESS/$address/" deploy/Caddyfile > /etc/caddy/Caddyfile
cp deploy/comind.service /etc/systemd/system/comind.service
systemctl daemon-reload
systemctl enable -q comind caddy
systemctl restart comind caddy
echo "Done. Open https://$address in a minute or two."
echo "Operator password:  sudo journalctl -u comind | grep 'operator login' | tail -1"
echo "Add an account:     cd /opt/comind && sudo -u comind .venv/bin/python -m hub.admin add-owner NAME --credits 500 --db /var/lib/comind/hub.db"
