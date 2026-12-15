#!/usr/bin/env bash
# Move Docker's and containerd's storage off the 70 GB root volume onto /home.
# Docker 29 here uses the containerd image store, so images live in /var/lib/containerd and both
# directories move.  SELinux is enforcing: the new paths are made label-equivalent to the old ones
# (semanage fcontext -e), so a full relabel keeps them right.
#
#   sudo deploy/move_docker_storage.sh move      # stop services, copy, reconfigure, start, verify
#   sudo deploy/move_docker_storage.sh cleanup   # after checking things work: delete the old copies
#   sudo deploy/move_docker_storage.sh rollback  # before cleanup: undo the config, use the old copies
#
# The old directories are renamed to *.old by `move` (a rename frees nothing; `cleanup` does).
set -euo pipefail

NEW=/home/container-storage
USER_NAME=${SUDO_USER:-tom}
REPO=$(cd "$(dirname "$0")/.." && pwd)
DAEMON_JSON=/etc/docker/daemon.json
CTRD_TOML=/etc/containerd/config.toml

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
say() { printf '\n== %s\n' "$*"; }
user_systemctl() { systemctl --machine="${USER_NAME}@" --user "$@"; }

stop_all() {
    say "pausing jobq and stopping the Jupyter container"
    sudo -u "$USER_NAME" python3 "$REPO/jobq.py" pause || true
    user_systemctl stop prism-jupyter.service || true
    local running
    running=$(docker ps --format '{{.Names}}' || true)
    if [[ -n "$running" ]]; then
        echo "containers still running, stop them first:" >&2; echo "$running" >&2; exit 1
    fi
    say "stopping docker and containerd"
    systemctl stop docker.socket docker.service containerd.service
}

start_all() {
    say "starting containerd and docker"
    systemctl start containerd.service docker.service
    user_systemctl start prism-jupyter.service || true
    sudo -u "$USER_NAME" python3 "$REPO/jobq.py" resume || true
}

case "${1:-}" in
move)
    [[ -e /var/lib/docker.old || -e /var/lib/containerd.old ]] && { echo "*.old exists: already moved?" >&2; exit 1; }
    [[ -e "$NEW" ]] && { echo "$NEW exists: remove it or finish/rollback the earlier move" >&2; exit 1; }

    say "clearing the docker build cache (rebuild cache only; frees root space for dnf)"
    docker builder prune -af || true

    if ! command -v semanage >/dev/null; then
        say "installing semanage (policycoreutils-python-utils)"
        dnf install -y policycoreutils-python-utils
    fi

    stop_all

    say "SELinux: $NEW/{docker,containerd} labelled like /var/lib/{docker,containerd}"
    semanage fcontext -a -e /var/lib/docker "$NEW/docker" 2>/dev/null || semanage fcontext -m -e /var/lib/docker "$NEW/docker"
    semanage fcontext -a -e /var/lib/containerd "$NEW/containerd" 2>/dev/null || semanage fcontext -m -e /var/lib/containerd "$NEW/containerd"

    say "copying (hard links, ACLs, xattrs, numeric ids)"
    mkdir -p "$NEW"; chmod 711 "$NEW"
    for d in docker containerd; do
        rsync -aHAX --numeric-ids --info=progress2 "/var/lib/$d/" "$NEW/$d/"
    done
    restorecon -R "$NEW"

    say "configuring the new roots"
    [[ -f "$DAEMON_JSON" ]] && cp -a "$DAEMON_JSON" "$DAEMON_JSON.bak"
    python3 - "$DAEMON_JSON" "$NEW/docker" <<'EOF'
import json, os, sys
p, root = sys.argv[1], sys.argv[2]
cfg = json.load(open(p)) if os.path.exists(p) else {}
cfg["data-root"] = root
os.makedirs(os.path.dirname(p), exist_ok=True)
json.dump(cfg, open(p, "w"), indent=2); open(p, "a").write("\n")
EOF
    cp -a "$CTRD_TOML" "$CTRD_TOML.bak"
    if grep -qE '^\s*root\s*=' "$CTRD_TOML"; then
        sed -i -E "s|^\s*root\s*=.*|root = \"$NEW/containerd\"|" "$CTRD_TOML"
    else
        sed -i -E "s|^#root = \"/var/lib/containerd\"|root = \"$NEW/containerd\"|" "$CTRD_TOML"
        grep -qE '^root = ' "$CTRD_TOML" || echo "root = \"$NEW/containerd\"" >> "$CTRD_TOML"
    fi

    say "keeping the old copies as *.old"
    mv /var/lib/docker /var/lib/docker.old
    mv /var/lib/containerd /var/lib/containerd.old

    start_all

    say "verify"
    docker info --format 'DockerRootDir: {{.DockerRootDir}}'
    ctr version >/dev/null && grep -E '^root' "$CTRD_TOML"
    docker images
    df -h / /home
    echo
    echo "If the images are all listed and Jupyter (:8888) works: sudo $0 cleanup"
    echo "If not:                                                  sudo $0 rollback"
    ;;
cleanup)
    [[ -d "$NEW/containerd" && -d "$NEW/docker" ]] || { echo "nothing moved" >&2; exit 1; }
    docker info --format '{{.DockerRootDir}}' | grep -qx "$NEW/docker" || { echo "docker is not using $NEW/docker" >&2; exit 1; }
    say "deleting /var/lib/docker.old and /var/lib/containerd.old"
    rm -rf /var/lib/docker.old /var/lib/containerd.old
    rm -f "$CTRD_TOML.bak" "$DAEMON_JSON.bak"
    df -h /
    ;;
rollback)
    [[ -d /var/lib/docker.old && -d /var/lib/containerd.old ]] || { echo "no *.old copies to go back to" >&2; exit 1; }
    stop_all
    mv /var/lib/docker.old /var/lib/docker
    mv /var/lib/containerd.old /var/lib/containerd
    if [[ -f "$DAEMON_JSON.bak" ]]; then mv "$DAEMON_JSON.bak" "$DAEMON_JSON"; else rm -f "$DAEMON_JSON"; fi
    mv "$CTRD_TOML.bak" "$CTRD_TOML"
    start_all
    echo "rolled back; the copy in $NEW is left for you to inspect or delete"
    ;;
*)
    sed -n '2,13p' "$0"; exit 1 ;;
esac
