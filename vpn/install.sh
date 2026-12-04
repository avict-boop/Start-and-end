#!/usr/bin/env bash
# VPN-сервер для обхода блокировок (Россия / Китай):
#   1) VLESS + Reality + XTLS-Vision  (TCP 443)   — основной
#   2) VLESS + Reality + XHTTP        (TCP 8443)  — запасной, если режут длинные TCP-сессии
#   3) Hysteria2 + obfs salamander    (UDP 443)   — быстрый, хорош для Китая
# Запуск на чистом Ubuntu 22.04/24.04 или Debian 12 от root:
#   bash install.sh
# Переменные (необязательно): SNI=www.microsoft.com  HY2=0 (отключить Hysteria2)
set -euo pipefail

SNI="${SNI:-www.microsoft.com}"
HY2="${HY2:-1}"
[[ $EUID -eq 0 ]] || { echo "Запустите от root: sudo bash install.sh"; exit 1; }

echo "==> Пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y curl openssl qrencode ca-certificates iproute2

echo "==> Проверка, что порт 443/tcp свободен"
if ss -ltnp | grep -qE ':443\s'; then
  echo "Порт 443/tcp занят (nginx/apache?). Освободите его и запустите снова."; ss -ltnp | grep -E ':443\s'; exit 1
fi

echo "==> Проверка, что $SNI отдаёт TLS 1.3"
if ! curl -sI --tlsv1.3 --max-time 10 "https://$SNI" >/dev/null; then
  echo "ВНИМАНИЕ: $SNI недоступен по TLS1.3 с этого сервера — задайте другой: SNI=... bash install.sh"; exit 1
fi

echo "==> BBR"
grep -q 'tcp_congestion_control=bbr' /etc/sysctl.conf || cat >> /etc/sysctl.conf <<SYS
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
SYS
sysctl -p >/dev/null || true

echo "==> Установка Xray"
bash -c "$(curl -fsSL https://github.com/XTLS/Xray-install/raw/main/install-release.sh)" @ install

UUID=$(xray uuid)
KEYS=$(xray x25519)
# Формат вывода отличается между версиями: берём значения после ':' в 1-й и 2-й строках
PRIV=$(echo "$KEYS" | sed -n 1p | awk -F': ' '{print $2}' | tr -d ' ')
PUB=$(echo "$KEYS"  | sed -n 2p | awk -F': ' '{print $2}' | tr -d ' ')
SID=$(openssl rand -hex 8)
XPATH="/$(openssl rand -hex 6)"
IP=$(curl -4 -fsS --max-time 10 https://api.ipify.org || curl -4 -fsS https://ifconfig.me)

cat > /usr/local/etc/xray/config.json <<JSON
{
  "log": { "loglevel": "warning" },
  "inbounds": [
    {
      "tag": "vless-vision", "listen": "0.0.0.0", "port": 443, "protocol": "vless",
      "settings": { "clients": [ { "id": "$UUID", "flow": "xtls-rprx-vision" } ], "decryption": "none" },
      "streamSettings": {
        "network": "tcp", "security": "reality",
        "realitySettings": { "dest": "$SNI:443", "serverNames": ["$SNI"], "privateKey": "$PRIV", "shortIds": ["$SID"] }
      },
      "sniffing": { "enabled": true, "destOverride": ["http", "tls", "quic"] }
    },
    {
      "tag": "vless-xhttp", "listen": "0.0.0.0", "port": 8443, "protocol": "vless",
      "settings": { "clients": [ { "id": "$UUID" } ], "decryption": "none" },
      "streamSettings": {
        "network": "xhttp", "xhttpSettings": { "path": "$XPATH", "mode": "auto" },
        "security": "reality",
        "realitySettings": { "dest": "$SNI:443", "serverNames": ["$SNI"], "privateKey": "$PRIV", "shortIds": ["$SID"] }
      },
      "sniffing": { "enabled": true, "destOverride": ["http", "tls", "quic"] }
    }
  ],
  "outbounds": [
    { "protocol": "freedom", "tag": "direct" },
    { "protocol": "blackhole", "tag": "block" }
  ],
  "routing": { "rules": [ { "type": "field", "ip": ["geoip:private"], "outboundTag": "block" } ] }
}
JSON

xray run -test -config /usr/local/etc/xray/config.json
systemctl enable --now xray
systemctl restart xray

LINK1="vless://$UUID@$IP:443?encryption=none&flow=xtls-rprx-vision&security=reality&sni=$SNI&fp=chrome&pbk=$PUB&sid=$SID&type=tcp#Reality-Vision"
LINK2="vless://$UUID@$IP:8443?encryption=none&security=reality&sni=$SNI&fp=chrome&pbk=$PUB&sid=$SID&type=xhttp&path=$(printf %s "$XPATH" | sed 's#/#%2F#g')&mode=auto#Reality-XHTTP"
LINK3=""

if [[ "$HY2" == "1" ]]; then
  echo "==> Установка Hysteria2"
  bash <(curl -fsSL https://get.hy2.sh/)
  mkdir -p /etc/hysteria
  openssl req -x509 -nodes -newkey ec:<(openssl ecparam -name prime256v1) \
    -keyout /etc/hysteria/key.pem -out /etc/hysteria/cert.pem -subj "/CN=bing.com" -days 3650 2>/dev/null
  chown hysteria:hysteria /etc/hysteria/*.pem 2>/dev/null || chmod 644 /etc/hysteria/*.pem
  HPASS=$(openssl rand -hex 16); OPASS=$(openssl rand -hex 16)
  PIN=$(openssl x509 -noout -fingerprint -sha256 -in /etc/hysteria/cert.pem | cut -d= -f2)
  cat > /etc/hysteria/config.yaml <<YAML
listen: :443
tls:
  cert: /etc/hysteria/cert.pem
  key: /etc/hysteria/key.pem
auth:
  type: password
  password: $HPASS
obfs:
  type: salamander
  salamander:
    password: $OPASS
masquerade:
  type: proxy
  proxy:
    url: https://www.bing.com
    rewriteHost: true
YAML
  systemctl enable --now hysteria-server.service
  systemctl restart hysteria-server.service
  LINK3="hysteria2://$HPASS@$IP:443?sni=bing.com&insecure=1&pinSHA256=$PIN&obfs=salamander&obfs-password=$OPASS#Hysteria2"
fi

# Открыть порты, если включён ufw (SSH не трогаем)
if command -v ufw >/dev/null && ufw status | grep -q active; then
  ufw allow 443/tcp; ufw allow 8443/tcp; ufw allow 443/udp
fi

OUT=/root/vpn-links.txt
{ echo "$LINK1"; echo "$LINK2"; [[ -n "$LINK3" ]] && echo "$LINK3"; } > "$OUT"
chmod 600 "$OUT"

echo; echo "================ ГОТОВО ================"
for L in "$LINK1" "$LINK2" "$LINK3"; do
  [[ -z "$L" ]] && continue
  echo; echo "$L"; qrencode -t ansiutf8 "$L"
done
echo; echo "Ссылки сохранены в $OUT"
echo "Статус: systemctl status xray hysteria-server"
