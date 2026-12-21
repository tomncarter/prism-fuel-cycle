#!/bin/bash
# One OpenMC GPU-fork run over several B60s, on compute2 alone or across compute2 + compute1.
#
#   deploy/gpu_mpi.sh [-l LAYOUT] WORKDIR [CMD...]          (run on compute2, as tom)
#
# LAYOUT: c2x1 (one card, 79:00.0), c2x2 (both compute2 cards), all4 (2 + 2 over the 100G link; default).
# WORKDIR: a directory on compute2 holding the v013 XML; outputs (statepoint, openmc.log) land there.
# CMD defaults to openmc-gpu-rank (sets ZE_AFFINITY_MASK from the local rank).
#
# How all4 works (2026-12-20, first test: t1 2.75x one card, identical k and tallies):
# - WORKDIR is rsynced to compute1:~prism/gpu_mpi/<name>, where a host-network container sleeps with
#   compute1's two cards (75:00.0, a8:00.0).
# - mpiexec runs in a host-network container here (intel-mpi image). Hydra's -bootstrap-exec is
#   deploy/hydra_bootstrap.sh, which reaches compute1's ranks with `ssh compute1 docker exec`.
# - MPMD (-host A -n 2 ... : -host B -n 2 ...) gives each host its own FI_TCP_IFACE; libfabric tcp over
#   the 100G link (MTU 9000, trusted zone). Ranks are pinned one per NUMA node = one per card.
# Not wired into gpuq: experimental (persistent workers first).
set -euo pipefail
LAYOUT=all4
while getopts "l:" o; do case $o in l) LAYOUT=$OPTARG ;; *) exit 2 ;; esac; done
shift $((OPTIND - 1))
W2=$(realpath "$1"); shift
[ $# -gt 0 ] || set -- openmc-gpu-rank
NAME=gpumpi-$(basename "$W2")
DEPLOY=$(dirname "$(realpath "$0")")
IMG=${GPU_MPI_IMAGE:-prism-openmc-gpu:intel-mpi}
XS=(-v /opt/data/openmc/xs:/xs:ro -e OPENMC_CROSS_SECTIONS=/xs/endfb-viii.0-hdf5/cross_sections.xml
    -e OMP_NUM_THREADS="${OMP_NUM_THREADS:-4}")
dev() { echo --device "$(readlink -f /dev/dri/by-path/pci-$1-render)"; }
GENV=(-genv ZE_ENABLE_PCI_ID_DEVICE_ORDER 1 -genv I_MPI_PIN_DOMAIN numa)

case $LAYOUT in
c2x1)
    DEVS="$(dev 0000:79:00.0)"
    MPI=(mpiexec -n 1 "${GENV[@]}" -genv I_MPI_FABRICS shm "$@") ;;
c2x2)
    DEVS="$(dev 0000:79:00.0) $(dev 0000:a8:00.0)"
    MPI=(mpiexec -n 2 "${GENV[@]}" -genv I_MPI_FABRICS shm "$@") ;;
all4)
    DEVS="$(dev 0000:79:00.0) $(dev 0000:a8:00.0)"
    W1=gpu_mpi/$(basename "$W2")
    ssh -o BatchMode=yes compute1 "mkdir -p $W1"
    rsync -a --delete --exclude 'statepoint.*' --exclude '*.log' "$W2/" "compute1:$W1/"
    ssh -o BatchMode=yes compute1 "docker rm -f $NAME >/dev/null 2>&1; docker run -d --name $NAME --network host \
        --shm-size 2g --device \$(readlink -f /dev/dri/by-path/pci-0000:75:00.0-render) \
        --device \$(readlink -f /dev/dri/by-path/pci-0000:a8:00.0-render) -u \$(id -u):\$(id -g) \
        -v \$HOME/$W1:/work -w /work ${XS[*]} --entrypoint sleep $IMG infinity" >/dev/null
    trap 'ssh -o BatchMode=yes compute1 "docker rm -f $NAME" >/dev/null 2>&1 || true' EXIT
    MPI=(mpiexec -bootstrap ssh -bootstrap-exec /opt/gpu_mpi/hydra_bootstrap.sh "${GENV[@]}"
         -genv I_MPI_FABRICS shm:ofi -genv FI_PROVIDER tcp
         -host 10.100.0.1 -n 2 -env FI_TCP_IFACE enp215s0np0 "$@" :
         -host 10.100.0.2 -n 2 -env FI_TCP_IFACE enp213s0np0 "$@") ;;
*) echo "unknown layout $LAYOUT (c2x1|c2x2|all4)" >&2; exit 2 ;;
esac

# shellcheck disable=SC2086  # DEVS is a list of --device args
docker run --rm --name "$NAME" --network host --shm-size 2g $DEVS \
    -u "$(id -u):$(id -g)" -v /etc/passwd:/etc/passwd:ro -v "$HOME/.ssh:$HOME/.ssh:ro" -e HOME="$HOME" \
    -v "$DEPLOY/hydra_bootstrap.sh:/opt/gpu_mpi/hydra_bootstrap.sh:ro" \
    -e GPU_MPI_REMOTE="$NAME" -e GPU_MPI_LOG=/work/hydra_bootstrap.log -e I_MPI_HYDRA_IFACE=enp215s0np0 \
    -v "$W2:/work" -w /work "${XS[@]}" "$IMG" "${MPI[@]}"
