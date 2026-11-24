#!/usr/bin/env bash
# Runs as root on a fresh Ubuntu LTS server. Installs an OpenVPN server with
# its own PKI and prints the client profile between markers at the end.
# Lines starting with "##" are progress steps shown in the app.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

PORT=1194
NET=10.66.0.0
APT="apt-get -q -y -o DPkg::Lock::Timeout=600"

echo "## Menunggu server selesai boot"
cloud-init status --wait >/dev/null 2>&1 || true

echo "## Menginstall OpenVPN"
$APT update
$APT install openvpn easy-rsa iptables openssl iproute2

echo "## Membuat sertifikat"
rm -rf /etc/openvpn/easy-rsa
make-cadir /etc/openvpn/easy-rsa
cd /etc/openvpn/easy-rsa
export EASYRSA_BATCH=1 EASYRSA_ALGO=ec EASYRSA_CURVE=prime256v1
./easyrsa init-pki
EASYRSA_REQ_CN="vipiny-ca" ./easyrsa build-ca nopass
./easyrsa build-server-full server nopass
./easyrsa build-client-full client nopass
install -m 600 pki/ca.crt pki/issued/server.crt pki/private/server.key /etc/openvpn/server/
openvpn --genkey secret /etc/openvpn/server/tc.key

echo "## Mengatur server VPN"
cat > /etc/openvpn/server/server.conf <<EOF
port $PORT
proto udp
dev tun
ca ca.crt
cert server.crt
key server.key
dh none
tls-crypt tc.key
topology subnet
server $NET 255.255.255.0
push "redirect-gateway def1 bypass-dhcp"
push "dhcp-option DNS 1.1.1.1"
push "dhcp-option DNS 8.8.8.8"
push "block-ipv6"
keepalive 10 60
data-ciphers AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305
user nobody
group nogroup
persist-key
persist-tun
explicit-exit-notify 1
verb 3
EOF

echo "net.ipv4.ip_forward=1" > /etc/sysctl.d/99-vipiny.conf
sysctl -q --system

IFACE=$(ip -4 route show default | awk '{print $5; exit}')
cat > /etc/systemd/system/vipiny-nat.service <<EOF
[Unit]
Description=Vipiny VPN NAT and firewall rules
Before=openvpn-server@server.service
After=network-online.target ufw.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/iptables -t nat -I POSTROUTING -s $NET/24 -o $IFACE -j MASQUERADE
ExecStart=/usr/sbin/iptables -I INPUT -p udp --dport $PORT -j ACCEPT
ExecStart=/usr/sbin/iptables -I FORWARD -s $NET/24 -j ACCEPT
ExecStart=/usr/sbin/iptables -I FORWARD -m state --state RELATED,ESTABLISHED -j ACCEPT
ExecStop=/usr/sbin/iptables -t nat -D POSTROUTING -s $NET/24 -o $IFACE -j MASQUERADE
ExecStop=/usr/sbin/iptables -D INPUT -p udp --dport $PORT -j ACCEPT
ExecStop=/usr/sbin/iptables -D FORWARD -s $NET/24 -j ACCEPT
ExecStop=/usr/sbin/iptables -D FORWARD -m state --state RELATED,ESTABLISHED -j ACCEPT

[Install]
WantedBy=multi-user.target
EOF

echo "## Menyalakan OpenVPN"
systemctl daemon-reload
systemctl enable --now vipiny-nat.service
systemctl enable --now openvpn-server@server.service
sleep 2
systemctl is-active --quiet openvpn-server@server.service

echo "## Menyiapkan profil koneksi"
echo "-----BEGIN VIPINY PROFILE-----"
cat <<EOF
client
dev tun
proto udp
remote @SERVER_IP@ $PORT
resolv-retry infinite
nobind
persist-key
persist-tun
remote-cert-tls server
data-ciphers AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305
verb 3
<ca>
$(cat pki/ca.crt)
</ca>
<cert>
$(openssl x509 -in pki/issued/client.crt)
</cert>
<key>
$(cat pki/private/client.key)
</key>
<tls-crypt>
$(cat /etc/openvpn/server/tc.key)
</tls-crypt>
EOF
echo "-----END VIPINY PROFILE-----"
