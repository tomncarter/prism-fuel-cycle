#!/usr/bin/env bash
set -euo pipefail

# Adjust if your cross_sections.xml is in a different subdir:
XS_XML="/xs/endfb-viii.0-hdf5/cross_sections.xml"
CHAIN_XML="/chain/chain_endfb80_fast.xml"

# Pin each run to one NUMA node (CPUs + memory) so two runs can go side by side:
#   NUMA_NODE=0 ./run_openmc.sh ...   # default
#   NUMA_NODE=1 ./run_openmc.sh ...
# RESERVE_CORES physical cores per node (default 2, i.e. 4 hardware threads) are left
# out of the container's cpuset for the OS, the dashboard, editors and builds; the
# container gets the node's other cores and THREADS defaults to their thread count
# (44 of 48 here).  RESERVE_CORES=0 gives the whole node.
NUMA_NODE="${NUMA_NODE:-0}"
RESERVE_CORES="${RESERVE_CORES:-2}"
NODE_CPUS="$(lscpu -p=CPU,CORE,NODE | grep -v '^#' | awk -F, -v n="${NUMA_NODE}" -v k="${RESERVE_CORES}" '
    $3==n { cpu[NR]=$1; core[NR]=$2; if (!($2 in seen)) { seen[$2]=1; order[++nc]=$2 } }
    END { for (i=1; i<=k && i<=nc; i++) skip[order[i]]=1
          for (j in cpu) if (!(core[j] in skip)) print cpu[j] }' | sort -n | paste -sd, -)"
NODE_NCPU="$(echo "${NODE_CPUS}" | tr ',' '\n' | wc -l)"
# SHARE=n: n jobs share this node (jobq runs two GPU-backed jobs per node): OpenMP threads default
# to NODE_NCPU / n; the cpuset stays the whole node, so either job can burst (CRAM) when the other idles.
SHARE="${SHARE:-1}"
THREADS="${THREADS:-$(( NODE_NCPU / SHARE ))}"

# DOCKER_NAME=<name> names the container (jobq.py uses jobq-<id>, so it can stop it exactly).
docker run --rm \
  ${DOCKER_NAME:+--name "${DOCKER_NAME}"} \
  --shm-size=2g \
  --cpuset-cpus="${NODE_CPUS}" \
  --cpuset-mems="${NUMA_NODE}" \
  -v "$(pwd):/work" \
  -v /opt/data/openmc/xs:/xs:ro \
  -v /opt/data/openmc/chain:/chain:ro \
  -e OPENMC_CROSS_SECTIONS="${XS_XML}" \
  -e OMP_NUM_THREADS="${THREADS}" \
  -e OPENBLAS_NUM_THREADS="${THREADS}" \
  -e MKL_NUM_THREADS="${THREADS}" \
  -w /work \
  prism-openmc \
  bash -lc "test -f '${XS_XML}' && test -f '${CHAIN_XML}' && exec \"\$@\"" -- "$@"
