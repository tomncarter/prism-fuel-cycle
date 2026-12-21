#!/usr/bin/env bash
# Root-only setup for a second compute host (compute1) and the 100G link between the hosts.
#
#   On compute1:  sudo ./setup_second_host.sh host [PUBKEY_FILE]   # docker, storage, prism user, data dir
#   On compute1:  sudo ./setup_second_host.sh link 10.100.0.2/30   # 100G link address
#   On compute2:  sudo deploy/setup_second_host.sh link 10.100.0.1/30
#   On compute2:  sudo deploy/setup_second_host.sh nfs-server [10.100.0.2]     # export the repo over the link
#   On compute1:  sudo ./setup_second_host.sh nfs-client [10.100.0.1]            # mount it at ~prism/prism-fuel-cycle
#
# `host` installs Docker CE with its storage on /home (the root LV is 70 GB; images are ~18 GB each),
# labelled for SELinux like /var/lib/{docker,containerd} (same as deploy/move_docker_storage.sh did on
# compute2), puts `prism` in docker/render/video, lets prism's systemd user units run without a login
# (linger), installs PUBKEY_FILE (default ./id_ed25519.pub) for prism's ssh, and creates
# /opt/data/openmc owned by prism for the cross sections and chain.
# `link` gives the 100 Gb/s port (the only UP interface at >= 100000 Mb/s) a static address, MTU 9000,
# and puts it in firewalld's trusted zone (a direct cable between the two hosts, nothing else on it).
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
say() { printf '\n== %s\n' "$*"; }
NEW=/home/container-storage

case "${1:-}" in
host)
    KEY=${2:-./id_ed25519.pub}
    [[ -f "$KEY" ]] || { echo "public key file $KEY not found" >&2; exit 1; }
    getent passwd prism >/dev/null || { echo "user prism does not exist" >&2; exit 1; }

    say "Docker CE repo and packages"
    dnf -y install dnf-plugins-core policycoreutils-python-utils nfs-utils rsync numactl
    dnf config-manager --add-repo https://download.docker.com/linux/rhel/docker-ce.repo
    dnf -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin
    # Docker's firewalld integration needs the iptables (nft) front end; a minimal EL10 install lacks
    # it and dockerd then dies with "INVALID_IPV: 'ipv4' is not a valid backend".
    dnf -y install iptables-nft
    systemctl restart firewalld
    systemctl reset-failed docker.service docker.socket containerd.service 2>/dev/null || true

    say "storage on $NEW (before the first start), SELinux labels"
    mkdir -p "$NEW/docker" "$NEW/containerd"; chmod 711 "$NEW"
    semanage fcontext -a -e /var/lib/docker "$NEW/docker" 2>/dev/null || semanage fcontext -m -e /var/lib/docker "$NEW/docker"
    semanage fcontext -a -e /var/lib/containerd "$NEW/containerd" 2>/dev/null || semanage fcontext -m -e /var/lib/containerd "$NEW/containerd"
    restorecon -R "$NEW"
    mkdir -p /etc/docker
    printf '{\n  "data-root": "%s/docker"\n}\n' "$NEW" > /etc/docker/daemon.json
    printf 'disabled_plugins = ["cri"]\nroot = "%s/containerd"\n' "$NEW" > /etc/containerd/config.toml
    systemctl enable containerd.service docker.service
    systemctl restart containerd.service docker.service

    say "prism: groups, linger, ssh key"
    usermod -aG docker,render,video prism
    usermod -aG docker "${SUDO_USER:-tom}" || true
    loginctl enable-linger prism
    install -d -m 700 -o prism -g prism /home/prism/.ssh
    touch /home/prism/.ssh/authorized_keys
    grep -qxF "$(cat "$KEY")" /home/prism/.ssh/authorized_keys || cat "$KEY" >> /home/prism/.ssh/authorized_keys
    chown prism:prism /home/prism/.ssh/authorized_keys; chmod 600 /home/prism/.ssh/authorized_keys
    restorecon -R /home/prism/.ssh

    say "data dir"
    install -d -m 755 -o prism -g prism /opt/data /opt/data/openmc

    say "verify"
    docker info --format 'DockerRootDir: {{.DockerRootDir}}  driver: {{.Driver}}'
    id prism
    loginctl show-user prism -p Linger
    df -h / /home
    ;;
link)
    ADDR=${2:?give the address, e.g. 10.100.0.2/30}
    IF=""
    for i in /sys/class/net/*; do
        s=$(cat "$i/speed" 2>/dev/null || echo 0)
        [[ "$s" -ge 100000 ]] && IF=$(basename "$i")
    done
    [[ -n "$IF" ]] || { echo "no 100G interface with link found" >&2; exit 1; }
    say "$IF -> $ADDR, MTU 9000, trusted zone"
    nmcli -t -f NAME con show | grep -qx hpc100g && nmcli con delete hpc100g
    nmcli con add type ethernet ifname "$IF" con-name hpc100g \
        ipv4.method manual ipv4.addresses "$ADDR" ipv6.method disabled \
        802-3-ethernet.mtu 9000 connection.zone trusted connection.autoconnect yes
    nmcli con up hpc100g
    ip -br addr show "$IF"; ip link show "$IF" | grep -o 'mtu [0-9]*'
    ;;
nfs-server)
    # compute2: export the repo (runs/ and the gpu spools in it) to the other end of the 100G link.
    # no_root_squash (2026-12-21): compute1's jobq containers run as root and write runs/ like compute2's.
    # Only the other end of the private 100G /30 link is allowed.
    CLIENT=${2:-10.100.0.2}
    REPO=$(cd "$(dirname "$0")/.." && pwd)
    dnf -y install nfs-utils
    LINE="$REPO $CLIENT(rw,sync,no_subtree_check,no_root_squash)"
    mkdir -p /etc/exports.d
    echo "$LINE" > /etc/exports.d/prism.exports
    setsebool -P nfs_export_all_rw 1
    systemctl enable --now nfs-server
    exportfs -ra; exportfs -v
    ;;
nfs-client)
    # compute1: mount compute2's repo in prism's home.  actimeo=1 so a worker sees new spool jobs
    # (and results) within a second instead of the default up-to-60 s directory cache.
    SERVER=${2:-10.100.0.1}
    SRC=${3:-/home/tom/prism-fuel-cycle}
    MNT=/home/prism/prism-fuel-cycle
    dnf -y install nfs-utils
    install -d -o prism -g prism "$MNT"
    OPTS="nfsvers=4.2,hard,proto=tcp,nconnect=8,actimeo=1,_netdev,nofail,x-systemd.automount"
    grep -q " $MNT " /etc/fstab || echo "$SERVER:$SRC $MNT nfs $OPTS 0 0" >> /etc/fstab
    systemctl daemon-reload
    mount "$MNT" 2>/dev/null || true
    ls "$MNT" >/dev/null && findmnt "$MNT"
    ;;
*)
    sed -n '2,17p' "$0"; exit 1 ;;
esac
