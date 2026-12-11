#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo from the NAS account that should be allowed to sign in." >&2
  exit 1
fi

LOGIN_USER=${SUDO_USER:-}
case "$LOGIN_USER" in
  ""|*[!A-Za-z0-9._-]*) echo "Could not identify a safe non-root login account." >&2; exit 1 ;;
esac
if ! getent passwd "$LOGIN_USER" >/dev/null; then
  echo "The invoking account does not exist on this NAS." >&2
  exit 1
fi
if [ "$LOGIN_USER" = root ]; then
  echo "Run this as the NAS login user with sudo; root is not allowed for dashboard sign-in." >&2
  exit 1
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y smartmontools python3-pam speedtest-cli

if ! getent group serverdash >/dev/null; then
  groupadd --system serverdash
fi
if ! getent passwd serverdash >/dev/null; then
  useradd --system --gid serverdash --home-dir /var/lib/serverdash --create-home --shell /usr/sbin/nologin serverdash
fi

install -d -o root -g root -m 0755 /opt/serverDash /opt/serverDash/static
install -d -o root -g serverdash -m 0750 /etc/serverdash
install -d -o serverdash -g serverdash -m 0750 /var/lib/serverdash
install -o root -g root -m 0644 "$SCRIPT_DIR/server.py" /opt/serverDash/server.py
install -o root -g root -m 0644 "$SCRIPT_DIR/privileged.py" /opt/serverDash/privileged.py
install -o root -g root -m 0644 "$SCRIPT_DIR/static/index.html" /opt/serverDash/static/index.html
install -o root -g root -m 0644 "$SCRIPT_DIR/static/login.html" /opt/serverDash/static/login.html
install -o root -g root -m 0644 "$SCRIPT_DIR/static/app.css" /opt/serverDash/static/app.css
install -o root -g root -m 0644 "$SCRIPT_DIR/static/app.js" /opt/serverDash/static/app.js
install -o root -g root -m 0644 "$SCRIPT_DIR/etc/serverdash.pam" /etc/pam.d/serverdash
install -o root -g root -m 0644 "$SCRIPT_DIR/systemd/serverdash-privileged.service" /etc/systemd/system/serverdash-privileged.service
install -o root -g root -m 0644 "$SCRIPT_DIR/systemd/serverdash.service" /etc/systemd/system/serverdash.service

SMART_DISK=$(smartctl --scan-open 2>/dev/null | awk 'NR == 1 {print $1}')
case "$SMART_DISK" in
  /dev/*) ;;
  *) SMART_DISK=/dev/sda ;;
esac
if [ ! -b "$SMART_DISK" ]; then
  SMART_DISK=/dev/sda
fi
printf 'SERVERDASH_ALLOWED_USER=%s\nSERVERDASH_DISK=%s\n' "$LOGIN_USER" "$SMART_DISK" > /etc/serverdash/environment
chown root:root /etc/serverdash/environment
chmod 0600 /etc/serverdash/environment

if [ ! -s /etc/serverdash/tls.crt ] || [ ! -s /etc/serverdash/tls.key ]; then
  CERT_TMP=$(mktemp -d)
  trap 'rm -rf "$CERT_TMP"' EXIT HUP INT TERM
  SHORT_HOST=$(hostname -s | tr -cd 'A-Za-z0-9.-')
  TS_HOST=$(tailscale status --json 2>/dev/null | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin).get("Self",{}).get("DNSName","").rstrip("."))' 2>/dev/null || true)
  TS_HOST=$(printf '%s' "$TS_HOST" | tr -cd 'A-Za-z0-9.-')
  {
    cat <<EOF
[req]
prompt = no
distinguished_name = subject
x509_extensions = server_cert
[subject]
CN = ${SHORT_HOST:-serverDash}
[server_cert]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = @names
[names]
EOF
    index=1
    for address in $(hostname -I 2>/dev/null || true); do
      case "$address" in
        *.*.*.*) printf 'IP.%s = %s\n' "$index" "$address"; index=$((index + 1)) ;;
      esac
    done
    printf 'IP.%s = 127.0.0.1\n' "$index"
    if [ -n "$SHORT_HOST" ]; then printf 'DNS.1 = %s\n' "$SHORT_HOST"; fi
    if [ -n "$TS_HOST" ]; then printf 'DNS.2 = %s\n' "$TS_HOST"; fi
  } > "$CERT_TMP/openssl.cnf"
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout /etc/serverdash/tls.key -out /etc/serverdash/tls.crt \
    -config "$CERT_TMP/openssl.cnf" -extensions server_cert >/dev/null 2>&1
  chown root:serverdash /etc/serverdash/tls.key /etc/serverdash/tls.crt
  chmod 0640 /etc/serverdash/tls.key /etc/serverdash/tls.crt
  rm -rf "$CERT_TMP"
  trap - EXIT HUP INT TERM
fi

systemctl daemon-reload
systemctl enable serverdash-privileged.service serverdash.service
if systemctl is-active --quiet serverdash-privileged.service; then
  systemctl restart serverdash-privileged.service
else
  systemctl start serverdash-privileged.service
fi
if systemctl is-active --quiet serverdash.service; then
  systemctl restart serverdash.service
else
  systemctl start serverdash.service
fi
echo "serverDash is running on HTTPS port 8443."

