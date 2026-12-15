#!/usr/bin/env bash
# Export ~/Downloads/wwii over NFSv4 to KVM guests on virbr0 only. Idempotent. Run with sudo.
set -euo pipefail

SRC="${SRC:-/home/dchristian/Downloads/wwii}"
EXPORT_DIR="/srv/nfs/wwii"
ALLOW_CIDR="${ALLOW_CIDR:-192.168.122.0/24}"   # virbr0 subnet
BIND_IP="${BIND_IP:-192.168.122.1}"            # virbr0 address
MODE="${MODE:-rw}"                              # ro | rw
OWNER_UID="${OWNER_UID:-1000}"                  # host uid/gid that guest writes map to (dchristian)

[[ $EUID -eq 0 ]] || { echo "Run with sudo" >&2; exit 1; }
[[ -d "$SRC" ]] || { echo "Missing $SRC" >&2; exit 1; }

apt-get update -qq
apt-get install -y nfs-kernel-server

# Bind mount (home dir is 750, so export a path outside it)
mkdir -p "$EXPORT_DIR"
BIND_OPTS="bind"; [[ $MODE == ro ]] && BIND_OPTS="bind,ro"
FSTAB_LINE="$SRC $EXPORT_DIR none $BIND_OPTS 0 0"
sed -i "\|[[:space:]]$EXPORT_DIR[[:space:]]|d" /etc/fstab
echo "$FSTAB_LINE" >> /etc/fstab
systemctl daemon-reload
mountpoint -q "$EXPORT_DIR" || mount "$EXPORT_DIR"
mount -o remount,bind,$MODE "$EXPORT_DIR"

# NFSv4 only, listen only on virbr0 address
mkdir -p /etc/nfs.conf.d
cat > /etc/nfs.conf.d/wwii.conf <<EOF
[nfsd]
vers2=n
vers3=n
vers4=y
vers4.1=y
vers4.2=y
host=$BIND_IP
EOF
systemctl mask --now rpcbind.service rpcbind.socket 2>/dev/null || true

# Export to the KVM subnet only
EXPORT_LINE="$EXPORT_DIR $ALLOW_CIDR($MODE,sync,no_subtree_check,all_squash,anonuid=$OWNER_UID,anongid=$OWNER_UID,sec=sys)"
sed -i "\|^$EXPORT_DIR |d" /etc/exports
echo "$EXPORT_LINE" >> /etc/exports

# Firewall: allow 2049 from KVM subnet only
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow in on virbr0 from "$ALLOW_CIDR" to any port 2049 proto tcp comment 'wwii nfs'
else
  echo "ufw inactive: nothing to open. Server is bound to $BIND_IP only."
fi

systemctl enable nfs-server
systemctl restart nfs-server
exportfs -ra
exportfs -v
echo
echo "Client mount (inside a guest):"
echo "  sudo apt install nfs-common"
echo "  sudo mkdir -p ~/Downloads/wwii"
echo "  sudo mount -t nfs4 -o $MODE,hard $BIND_IP:/srv/nfs/wwii ~/Downloads/wwii"
echo "fstab: $BIND_IP:/srv/nfs/wwii  /home/<user>/Downloads/wwii  nfs4  $MODE,hard,_netdev,nofail  0 0"
