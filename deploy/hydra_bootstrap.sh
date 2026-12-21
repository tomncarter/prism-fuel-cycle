#!/bin/sh
# Hydra bootstrap for deploy/gpu_mpi.sh (runs inside the mpiexec container on compute2).
# Hydra calls it as:  hydra_bootstrap.sh [ssh options] HOST CMD...
# Ranks for this host run here; compute1's run inside its waiting container ($GPU_MPI_REMOTE).
[ -n "$GPU_MPI_LOG" ] && echo "$(date +%T) $*" >> "$GPU_MPI_LOG"
while [ "${1#-}" != "$1" ]; do shift; done
host=$1; shift
case $host in
    10.100.0.1|compute2|localhost|127.0.0.1) exec "$@" ;;
esac
q=""
for a in "$@"; do q="$q '$(printf %s "$a" | sed "s/'/'\\\\''/g")'"; done
exec ssh -o BatchMode=yes compute1 "docker exec -i $GPU_MPI_REMOTE $q"
