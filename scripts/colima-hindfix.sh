#!/usr/bin/env bash
# Set up a Colima VM that only hindfix uses (macOS, Apple silicon or Intel).
#
#   scripts/colima-hindfix.sh            # create/start the "hindfix" profile
#   GVISOR=1 scripts/colima-hindfix.sh   # also install gVisor (runsc) in it
#   USERNS=1 scripts/colima-hindfix.sh   # also remap container uids (userns-remap)
#
# The two combine (GVISOR=1 USERNS=1). USERNS=1 turns off Colima's containerd
# image store in this VM (Docker can't remap uids with it), so images are
# rebuilt once.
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
fi

# the VM's Docker settings (Colima writes daemon.json from colima.yaml)
if [[ "${GVISOR:-0}" == 1 || "${USERNS:-0}" == 1 ]]; then
  GVISOR=${GVISOR:-0} USERNS=${USERNS:-0} python3 - "$CONF" <<'EOF'
import os, re, sys
path = sys.argv[1]
text = open(path).read()
want = []
if os.environ["GVISOR"] == "1":
    want.append("  runtimes:\n    runsc:\n      path: /usr/local/bin/runsc\n")
if os.environ["USERNS"] == "1":
    want.append("  userns-remap: default\n  features:\n    containerd-snapshotter: false\n")
m = re.search(r"^docker:(?: \{\})?\n((?:  .*\n)*)", text, flags=re.M)
if not m:
    sys.exit(f"{path}: no docker: section found; add by hand:\n" + "".join(want))
body = m.group(1)
for block in want:
    key = block.split(":")[0].strip()
    if re.search(rf"^  {re.escape(key)}:", body, flags=re.M):
        if block not in body:
            sys.exit(f"{path}: docker.{key} is already set differently; set it by hand:\n{block}")
        continue
    body += block
open(path, "w").write(text[:m.start()] + "docker:\n" + body + text[m.end():])
EOF
  colima restart -p "$PROFILE"
fi
if [[ "${GVISOR:-0}" == 1 ]]; then
  docker --context "colima-$PROFILE" info --format '{{json .Runtimes}}' | grep -q '"runsc"' \
    || { echo "Docker in the VM did not pick up runsc" >&2; exit 1; }
  docker --context "colima-$PROFILE" run --rm --runtime runsc busybox uname -r
fi
if [[ "${USERNS:-0}" == 1 ]]; then
  docker --context "colima-$PROFILE" info --format '{{.SecurityOptions}}' | grep -q 'name=userns' \
    || { echo "Docker in the VM did not turn on userns-remap" >&2; exit 1; }
  echo "userns-remap on: container root is an unprivileged uid in the VM"
fi

# `colima start -p` makes its context the current one; put the old one back
if [[ -n "$previous" && "$previous" != "colima-$PROFILE" ]]; then
  docker context use "$previous" >/dev/null && echo "docker CLI context is still $previous"
fi
echo "done: set [sandbox] docker_context = \"colima-$PROFILE\" in hindfix.toml"
