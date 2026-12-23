#!/usr/bin/env bash
# ==============================================================================
# SmartBilling POS - Private AIC Cloud Ubuntu 24.04 VPS Deployment Script
# Tested for 1 vCPU / 1 GB RAM VPS instances (e.g., *.aiccloud.online)
# Usage:
#   chmod +x deploy_aic_vps.sh
#   sudo ./deploy_aic_vps.sh https://vf1vw.aiccloud.online
# ==============================================================================

set -euo pipefail

CLOUD_URL="${1:-https://vf1vw.aiccloud.online}"
CLOUD_URL="${CLOUD_URL%/}"
DOMAIN="${CLOUD_URL#https://}"
DOMAIN="${DOMAIN#http://}"
APP_DIR="/opt/aic-billing"
DATA_DIR="/var/lib/aic-billing"
REPO_URL="https://github.com/mathan003/Billing-Software.git"

echo "==================================================================="
echo "  Deploying SmartBilling AIC Cloud Server"
echo "  Target URL : ${CLOUD_URL}"
echo "  App Dir    : ${APP_DIR}"
echo "  Data Dir   : ${DATA_DIR}"
echo "==================================================================="

# 1. Add swap on full VMs if none exists (non-fatal on LXC/Proxmox containers)
if [ "$(swapon --show | wc -l)" -le 1 ] && [ ! -f /swapfile ]; then
    echo "[*] Attempting to add 1 GB swapfile (skipped automatically on LXC containers)..."
    (fallocate -l 1G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1024) && \
    chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile && \
    (grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab) || \
    { rm -f /swapfile; echo "[*] Container/LXC swap managed by host; continuing."; }
fi

# 2. Install system packages
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3 python3-venv python3-dev build-essential git nginx curl

# 3. Clone or update repository
if [ -d "${APP_DIR}/.git" ]; then
    echo "[*] Pulling latest code into ${APP_DIR}..."
    git -C "${APP_DIR}" fetch origin main
    git -C "${APP_DIR}" reset --hard origin/main
else
    echo "[*] Cloning repository into ${APP_DIR}..."
    git clone "${REPO_URL}" "${APP_DIR}"
fi

# 4. Persistent data directory (never touched by code updates)
mkdir -p "${DATA_DIR}"

# 5. Python virtualenv + dependencies (server subset)
if [ ! -d "${APP_DIR}/venv" ]; then
    python3 -m venv "${APP_DIR}/venv"
fi
"${APP_DIR}/venv/bin/pip" install --upgrade pip
"${APP_DIR}/venv/bin/pip" install -r "${APP_DIR}/backend/requirements.txt" gunicorn

# 6. Configure backend/.env for Private AIC Cloud (overwrite git default .env if not already configured for /var/lib/aic-billing)
ENV_FILE="${APP_DIR}/backend/.env"
if [ ! -f "${ENV_FILE}" ] || ! grep -q "LOCAL_DB_PATH=${DATA_DIR}/aic_cloud.sqlite3" "${ENV_FILE}"; then
    GEN_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(50))')"
    cat > "${ENV_FILE}" <<EOF
SECRET_KEY=${GEN_SECRET}
DEBUG=False
ALLOWED_HOSTS=*
CLOUD_SERVER_URL=${CLOUD_URL}
CSRF_TRUSTED_ORIGINS=${CLOUD_URL},http://${DOMAIN},https://*.aiccloud.online
USE_SQLITE=True
LOCAL_DB_PATH=${DATA_DIR}/aic_cloud.sqlite3
EOF
    chmod 600 "${ENV_FILE}"
fi

# Export VPS environment explicitly for manage.py
set -a
. "${ENV_FILE}"
set +a

# 7. Run Django migrations + staticfiles collection
cd "${APP_DIR}/backend"
"${APP_DIR}/venv/bin/python" manage.py migrate --noinput
"${APP_DIR}/venv/bin/python" manage.py collectstatic --noinput

# Enable SQLite WAL mode for concurrent Web + Desktop POS sync
if command -v python3 >/dev/null 2>&1; then
    "${APP_DIR}/venv/bin/python" -c "import sqlite3; c=sqlite3.connect('${DATA_DIR}/aic_cloud.sqlite3'); c.execute('PRAGMA journal_mode=WAL;'); c.execute('PRAGMA synchronous=NORMAL;'); c.close()"
fi

# 8. Create Gunicorn systemd service (sized cleanly for 1 GB RAM)
cat > /etc/systemd/system/aic-billing.service <<EOF
[Unit]
Description=SmartBilling AIC Cloud Django Service
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=${APP_DIR}/backend
EnvironmentFile=${ENV_FILE}
ExecStart=${APP_DIR}/venv/bin/gunicorn billing_backend.wsgi:application --bind 127.0.0.1:8000 --workers 2 --threads 4 --timeout 120
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable aic-billing
systemctl restart aic-billing

# 9. Configure Nginx reverse proxy
cat > /etc/nginx/sites-available/aic-billing <<EOF
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name ${DOMAIN} _;

    client_max_body_size 25M;

    location /static/ {
        alias ${APP_DIR}/backend/staticfiles/;
        expires 7d;
        access_log off;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 120s;
    }
}
EOF

rm -f /etc/nginx/sites-enabled/default
ln -sf /etc/nginx/sites-available/aic-billing /etc/nginx/sites-enabled/aic-billing
nginx -t
systemctl restart nginx

echo "==================================================================="
echo "  Deployment complete!"
echo "  Health check: curl -s ${CLOUD_URL}/api/health/"
echo "==================================================================="
