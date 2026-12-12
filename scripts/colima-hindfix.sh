#!/usr/bin/env bash
# Set up a Colima VM that only hindfix uses (macOS, Apple silicon or Intel).
#
#   scripts/colima-hindfix.sh            # create/start the "hindfix" profile
#   GVISOR=1 scripts/colima-hindfix.sh   # also install gVisor (runsc) in it
#
# The VM sees only ~/.cache/hindfix from this Mac (where hindfix puts its
# workspaces), and holds no other project's containers or images. Then add to
# hindfix.toml:
#
#   [sandbox]
#   docker_context = "colima-hindfix"
#   # runtime = "gvisor"   # with GVISOR=1
#
# Your other Docker work keeps using your usual Colima VM: this script puts the
# docker CLI's current context back the way it found it.
#
# Settings (environment): PROFILE (hindfix), CPUS (4), MEMORY (4, GiB),
# DISK (20, GiB; the disk file grows as it fills), GVISOR_RELEASE.
# Colima VMs each reserve their memory: on an 8 GB Mac, stop the other one
# first (`colima stop`).
set -euo pipefail

PROFILE=${PROFILE:-hindfix}
CPUS=${CPUS:-4}
MEMORY=${MEMORY:-4}
DISK=${DISK:-20}
GVISOR_RELEASE=${GVISOR_RELEASE:-20261207.4}
CONF="${COLIMA_HOME:-$HOME/.colima}/$PROFILE/colima.yaml"

command -v colima >/dev/null || { echo "colima is not installed: brew install colima docker" >&2; exit 1; }
command -v docker >/dev/null || { echo "the docker CLI is not installed: brew install docker" >&2; exit 1; }

previous=$(docker context show 2>/dev/null || true)
mkdir -p "$HOME/.cache/hindfix"

if colima status -p "$PROFILE" >/dev/null 2>&1; then
  echo "colima profile $PROFILE is already running"
else
  colima start -p "$PROFILE" --cpu "$CPUS" --memory "$MEMORY" --disk "$DISK" \
    --vm-type vz --mount-type virtiofs --mount "$HOME/.cache/hindfix:w"
fi

if [[ "${GVISOR:-0}" == 1 ]]; then
  arch=$(colima ssh -p "$PROFILE" -- uname -m)
  url="https://storage.googleapis.com/gvisor/releases/release/$GVISOR_RELEASE/$arch/gvisor.tar.bz2"
  echo "installing gVisor $GVISOR_RELEASE ($arch) in the VM"
  # checksum checked inside the VM before anything is unpacked; python3 unpacks
  # (the VM image has no bzip2), refusing links and paths outside the target
  colima ssh -p "$PROFILE" -- sh -c "set -e; d=\$(mktemp -d); cd \$d
    curl -fsSLO '$url'; curl -fsSLO '$url.sha512'
    sha512sum -c gvisor.tar.bz2.sha512
    sudo python3 -c 'import tarfile; tarfile.open(\"gvisor.tar.bz2\").extractall(\"/usr/local/bin\", filter=\"data\")'
    sudo chown -R root:root /usr/local/bin/runsc /usr/local/bin/containerd-shim-runsc-v1 /usr/local/bin/gvisor-bin
    cd /; rm -rf \$d; runsc --version | head -1"
  # register it with the VM's Docker (Colima writes daemon.json from this file)
  python3 - "$CONF" <<'EOF'
import re, sys
path = sys.argv[1]
text = open(path).read()
block = "docker:\n  runtimes:\n    runsc:\n      path: /usr/local/bin/runsc\n"
if "path: /usr/local/bin/runsc" not in text:
    new, n = re.subn(r"^docker: \{\}\n", block, text, count=1, flags=re.M)
    if n != 1:
        sys.exit(f"{path}: its docker: section is not empty; add the runsc runtime by hand:\n{block}")
    open(path, "w").write(new)
EOF
  colima restart -p "$PROFILE"
  docker --context "colima-$PROFILE" info --format '{{json .Runtimes}}' | grep -q '"runsc"' \
    || { echo "Docker in the VM did not pick up runsc" >&2; exit 1; }
  docker --context "colima-$PROFILE" run --rm --runtime runsc busybox uname -r
fi

# `colima start -p` makes its context the current one; put the old one back
if [[ -n "$previous" && "$previous" != "colima-$PROFILE" ]]; then
  docker context use "$previous" >/dev/null && echo "docker CLI context is still $previous"
fi
echo "done: set [sandbox] docker_context = \"colima-$PROFILE\" in hindfix.toml"
