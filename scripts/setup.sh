#!/usr/bin/env bash
# One-time environment setup (run inside WSL2 as root).
# - installs xfsprogs / squashfs-tools
# - downloads the latest Firecracker release (firecracker + snapshot-editor)
# - creates a reflink-enabled XFS loop image and mounts it
# - downloads the Firecracker CI guest kernel + Ubuntu rootfs and builds an ext4 rootfs with an SSH key
set -euo pipefail

DATA="${STEPBACK_DATA:-/root/stepback-data}"
XFS_SIZE="${STEPBACK_XFS_SIZE:-40G}"
ROOTFS_SIZE="${STEPBACK_ROOTFS_SIZE:-4G}"
ARCH="$(uname -m)"

mkdir -p "$DATA/bin" "$DATA/mnt"

need=()
command -v mkfs.xfs >/dev/null || need+=(xfsprogs)
command -v unsquashfs >/dev/null || need+=(squashfs-tools)
command -v iptables >/dev/null || need+=(iptables)
if [ ${#need[@]} -gt 0 ]; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need[@]}"
fi

# --- Firecracker release -------------------------------------------------
if [ ! -x "$DATA/bin/firecracker" ]; then
    release_url="https://github.com/firecracker-microvm/firecracker/releases"
    latest=$(basename "$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$release_url/latest")")
    tmp=$(mktemp -d)
    curl -fsSL "$release_url/download/$latest/firecracker-$latest-$ARCH.tgz" | tar -xz -C "$tmp"
    cp "$tmp/release-$latest-$ARCH/firecracker-$latest-$ARCH" "$DATA/bin/firecracker"
    cp "$tmp/release-$latest-$ARCH/snapshot-editor-$latest-$ARCH" "$DATA/bin/snapshot-editor"
    chmod +x "$DATA/bin/"*
    rm -rf "$tmp"
fi
"$DATA/bin/firecracker" --version | head -1

# --- XFS loop image with reflink ------------------------------------------
if ! mountpoint -q "$DATA/mnt"; then
    if [ ! -f "$DATA/xfs.img" ]; then
        truncate -s "$XFS_SIZE" "$DATA/xfs.img"
        mkfs.xfs -q -m reflink=1 "$DATA/xfs.img"
    fi
    mount -o loop "$DATA/xfs.img" "$DATA/mnt"
fi
xfs_info "$DATA/mnt" | grep -o 'reflink=[01]'

# --- guest kernel + rootfs ------------------------------------------------
BASE="$DATA/mnt/base"
mkdir -p "$BASE"
if [ ! -f "$BASE/rootfs.ext4" ]; then
    S3="https://s3.amazonaws.com/spec.ccfc.min"
    prefix=$(curl -fsSL "$S3?list-type=2&prefix=firecracker-ci/&delimiter=/" \
        | grep -oP "(?<=<Prefix>)firecracker-ci/[0-9]{8}-[^/]+/(?=</Prefix>)" | sort | tail -1)
    kernel_key=$(curl -fsSL "$S3?list-type=2&prefix=${prefix}${ARCH}/vmlinux-" \
        | grep -oP "(?<=<Key>)(${prefix}${ARCH}/vmlinux-[0-9]+\.[0-9]+\.[0-9]{1,3})(?=</Key>)" | sort -V | tail -1)
    ubuntu_key=$(curl -fsSL "$S3?list-type=2&prefix=${prefix}${ARCH}/ubuntu-" \
        | grep -oP "(?<=<Key>)(${prefix}${ARCH}/ubuntu-[0-9]+\.[0-9]+\.squashfs)(?=</Key>)" | sort -V | tail -1)
    echo "kernel: $kernel_key"
    echo "rootfs: $ubuntu_key"
    curl -fsSL -o "$BASE/vmlinux" "$S3/$kernel_key"
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/rootfs.squashfs" "$S3/$ubuntu_key"
    unsquashfs -q -d "$tmp/root" "$tmp/rootfs.squashfs"
    [ -f "$BASE/id_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -f "$BASE/id_ed25519"
    mkdir -p "$tmp/root/root/.ssh"
    cp "$BASE/id_ed25519.pub" "$tmp/root/root/.ssh/authorized_keys"
    chmod 700 "$tmp/root/root/.ssh"; chmod 600 "$tmp/root/root/.ssh/authorized_keys"
    chown -R root:root "$tmp/root"
    truncate -s "$ROOTFS_SIZE" "$BASE/rootfs.ext4"
    mkfs.ext4 -q -d "$tmp/root" -F "$BASE/rootfs.ext4"
    rm -rf "$tmp"
fi
bash "$(dirname "$0")/install-guest-agent.sh"
ls -lh "$BASE"
echo "setup done: $DATA"
