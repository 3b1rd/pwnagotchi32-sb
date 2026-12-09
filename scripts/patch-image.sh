#!/usr/bin/env bash
# patch-image.sh - patch a pwnagotchi-ai32 image with the files from the repo.
# Host: Fedora (or any Linux with qemu-user-static). Run as root.
#
#   sudo dnf install -y qemu-user-static rsync e2fsprogs util-linux xz
#   sudo ./patch-image.sh -i pwnagotchi-ai32.233.img.xz -r ./pwnagotchi32-sb-main -c   # inspect only
#   sudo ./patch-image.sh -i pwnagotchi-ai32.233.img.xz -r ./pwnagotchi32-sb-main -g 512 -x
#
# The original image is never modified: everything happens on a copy
# (<out>/<name>.img.partial) which is renamed only after all checks passed.
set -Eeuo pipefail

SITE_REL="usr/local/lib/python3.9/dist-packages"
ROOT_PART=2
BOOT_PART=1
DNS="1.1.1.1 8.8.8.8"

IMG_IN="" REPO="" OUT="./out" GROW=0 SYNC=0 XZ=0 CHECK=0 NOCHROOT=0
LOOP="" MNT="" WORK="" CHROOT_READY=0

usage() {
  cat <<EOF
Usage: sudo $0 -i IMAGE(.img|.img.xz) -r REPO_DIR [options]
  -i FILE   input image
  -r DIR    repo root (pwnagotchi/, bin/, requirements.txt)
  -o DIR    output directory (default ./out)
  -g MB     grow the root partition by MB before patching (default 0)
  -s        also sync builder/data -> / (systemd units, launchers, pwnlib)
  -x        compress the result to .img.xz (+ .sha256)
  -c        check only: mount a throw-away copy, report versions/deps, change nothing
  -N        no chroot/qemu: only replace files, skip pip and import tests
EOF
  exit "${1:-1}"
}

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '    \033[32mok\033[0m  %s\n' "$*"; }
warn() { printf '    \033[33mWARN\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

while getopts "i:r:o:g:sxcNh" o; do
  case $o in
    i) IMG_IN=$OPTARG ;; r) REPO=$OPTARG ;; o) OUT=$OPTARG ;; g) GROW=$OPTARG ;;
    s) SYNC=1 ;; x) XZ=1 ;; c) CHECK=1 ;; N) NOCHROOT=1 ;; h) usage 0 ;; *) usage ;;
  esac
done
[[ -n $IMG_IN && -n $REPO ]] || usage
[[ $EUID -eq 0 ]] || die "run as root (sudo)"
[[ -f $IMG_IN ]] || die "image not found: $IMG_IN"
REPO=$(cd "$REPO" && pwd)
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)

# ---------------------------------------------------------------- cleanup
chroot_teardown() {
  [[ -n $MNT && -d $MNT/etc ]] || return 0
  rm -f "$MNT/usr/sbin/policy-rc.d" "$MNT/usr/bin/qemu-arm-static"
  [[ -e $MNT/etc/ld.so.preload.patch ]] && mv -f "$MNT/etc/ld.so.preload.patch" "$MNT/etc/ld.so.preload"
  if [[ -e $MNT/etc/resolv.conf.patch ]]; then
    rm -f "$MNT/etc/resolv.conf"; mv -f "$MNT/etc/resolv.conf.patch" "$MNT/etc/resolv.conf"
  elif [[ -e $MNT/etc/resolv.conf.patch.none ]]; then
    rm -f "$MNT/etc/resolv.conf" "$MNT/etc/resolv.conf.patch.none"
  fi
  rm -rf "$MNT/root/.cache" "$MNT/tmp/pwn-req"* 2>/dev/null || true
}
unmount_all() {
  chroot_teardown
  local m
  for m in dev/pts dev proc sys boot ""; do
    if [[ -n $MNT ]] && mountpoint -q "$MNT/$m" 2>/dev/null; then umount -l "$MNT/$m" 2>/dev/null || true; fi
  done
}
cleanup() {
  local rc=$?
  set +e
  unmount_all
  [[ -n $LOOP ]] && losetup -d "$LOOP" 2>/dev/null
  [[ -n $MNT ]] && rmdir "$MNT" 2>/dev/null
  if (( rc != 0 )); then
    echo; warn "FAILED (exit $rc). Original image untouched. Partial copy: ${PART:-none}"
  fi
  exit $rc
}
trap cleanup EXIT
trap 'die "interrupted"' INT TERM

# ---------------------------------------------------------------- preflight
info "preflight"
need=(losetup mount umount rsync e2fsck resize2fs sfdisk sha256sum tar python3)
(( XZ )) && need+=(xz); [[ $IMG_IN == *.xz ]] && need+=(xz)
(( NOCHROOT )) || need+=(chroot)
for c in "${need[@]}"; do command -v "$c" >/dev/null || die "missing command: $c  (sudo dnf install -y qemu-user-static rsync e2fsprogs util-linux xz)"; done
if (( ! NOCHROOT )); then
  command -v qemu-arm-static >/dev/null || die "qemu-arm-static missing: sudo dnf install -y qemu-user-static"
  [[ -e /proc/sys/fs/binfmt_misc/qemu-arm ]] || { systemctl restart systemd-binfmt 2>/dev/null || true; }
  [[ -e /proc/sys/fs/binfmt_misc/qemu-arm ]] || die "qemu-arm binfmt handler not registered (try: sudo systemctl restart systemd-binfmt)"
fi
for f in pwnagotchi/__init__.py bin/pwnagotchi bin/pwnygen requirements.txt pwnagotchi/_version.py; do
  [[ -f $REPO/$f ]] || die "repo is missing $f"
done
# CRLF in a shebang script = unbootable pwnagotchi
if grep -lU $'\r' "$REPO/bin/pwnagotchi" "$REPO/bin/pwnygen" >/dev/null 2>&1; then
  die "CRLF line endings in bin/pwnagotchi or bin/pwnygen - convert with dos2unix"
fi
NEW_VER=$(sed -nE "s/.*__version__\s*=\s*['\"]([^'\"]+)['\"].*/\1/p" "$REPO/pwnagotchi/_version.py")
ok "repo version: $NEW_VER"

# ---------------------------------------------------------------- image copy
NAME=$(basename "$IMG_IN"); NAME=${NAME%.xz}; NAME=${NAME%.img}
PART="$OUT/${NAME}.patched.img.partial"
FINAL="$OUT/${NAME}.patched.img"
info "preparing working copy: $PART"
if [[ $IMG_IN == *.xz ]]; then xz -dc "$IMG_IN" > "$PART"; else cp --reflink=auto "$IMG_IN" "$PART"; fi

if (( GROW > 0 )); then
  info "growing image by ${GROW} MB"
  truncate -s "+${GROW}M" "$PART"
  echo ", +" | sfdisk --no-reread -N "$ROOT_PART" "$PART" >/dev/null
fi

# ---------------------------------------------------------------- mount
info "attaching and mounting"
LOOP=$(losetup -fP --show "$PART")
for _ in $(seq 20); do [[ -b ${LOOP}p${ROOT_PART} ]] && break; sleep 0.2; done
[[ -b ${LOOP}p${ROOT_PART} ]] || die "partition ${LOOP}p${ROOT_PART} did not appear"
sfdisk -l "$LOOP" | sed 's/^/    /'
if (( GROW > 0 )); then
  e2fsck -fy "${LOOP}p${ROOT_PART}" || [[ $? -le 1 ]]
  resize2fs "${LOOP}p${ROOT_PART}"
fi
MNT=$(mktemp -d /var/tmp/pwnpatch.XXXXXX)
mount "${LOOP}p${ROOT_PART}" "$MNT"
mount "${LOOP}p${BOOT_PART}" "$MNT/boot"
SITE="$MNT/$SITE_REL"
[[ -d $SITE ]] || die "$SITE_REL not found in the image (different Python version?)"
df -h "$MNT" | sed 's/^/    /'

OLD_VER=$(sed -nE "s/.*__version__\s*=\s*['\"]([^'\"]+)['\"].*/\1/p" "$SITE/pwnagotchi/_version.py" 2>/dev/null || true)
ok "image has pwnagotchi: ${OLD_VER:-?}  ->  will become: $NEW_VER"

# ---------------------------------------------------------------- chroot helpers
chroot_setup() {
  (( CHROOT_READY )) && return 0
  mountpoint -q "$MNT/proc"    || mount -t proc proc "$MNT/proc"
  mountpoint -q "$MNT/sys"     || mount -t sysfs sysfs "$MNT/sys"
  mountpoint -q "$MNT/dev"     || mount --bind /dev "$MNT/dev"
  mountpoint -q "$MNT/dev/pts" || mount -t devpts devpts "$MNT/dev/pts"
  install -m 0755 "$(command -v qemu-arm-static)" "$MNT/usr/bin/qemu-arm-static"
  if [[ -e $MNT/etc/resolv.conf || -L $MNT/etc/resolv.conf ]]; then
    mv "$MNT/etc/resolv.conf" "$MNT/etc/resolv.conf.patch"
  else : > "$MNT/etc/resolv.conf.patch.none"; fi
  for d in $DNS; do echo "nameserver $d"; done > "$MNT/etc/resolv.conf"
  # libarmmem preload breaks under qemu
  [[ -f $MNT/etc/ld.so.preload ]] && mv "$MNT/etc/ld.so.preload" "$MNT/etc/ld.so.preload.patch"
  printf '#!/bin/sh\nexit 101\n' > "$MNT/usr/sbin/policy-rc.d"; chmod 755 "$MNT/usr/sbin/policy-rc.d"
  CHROOT_READY=1
}
cr() {  # run a command inside the image as an emulated Pi Zero (armv6)
  QEMU_CPU=arm1176 chroot "$MNT" /usr/bin/env -i HOME=/root LANG=C.UTF-8 QEMU_CPU=arm1176 \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "$@"
}


# ---------------------------------------------------------------- requirements vs image
req_check() {  # compare requirements.txt with what is installed in the mounted rootfs (target: py3.9 / armv6l)
  python3 - "$MNT" "$REPO/requirements.txt" <<'PY'
import sys, re, glob, os
try:
    from packaging.requirements import Requirement
    from packaging.version import Version, InvalidVersion
    from packaging.utils import canonicalize_name
except ImportError:
    print("    packaging not installed on host (sudo dnf install python3-packaging) - skipped"); sys.exit(2)
root, reqfile = sys.argv[1], sys.argv[2]
sites = ["usr/local/lib/python3.9/dist-packages", "usr/lib/python3/dist-packages", "usr/lib/python3.9/dist-packages"]
inst = {}
def meta(path):
    n = v = None
    try:
        for line in open(path, encoding="utf8", errors="ignore"):
            if line.startswith("Name:") and n is None: n = line.split(":",1)[1].strip()
            elif line.startswith("Version:") and v is None: v = line.split(":",1)[1].strip()
            if n and v: break
    except OSError: pass
    return n, v
for site in sites:
    d = os.path.join(root, site)
    for e in glob.glob(d + "/*.dist-info") + glob.glob(d + "/*.egg-info"):
        n, v = meta(os.path.join(e, "METADATA") if os.path.isdir(e) and os.path.exists(os.path.join(e,"METADATA")) else os.path.join(e, "PKG-INFO"))
        if not n:
            m = re.match(r"(.+?)-(\d[^-]*)", os.path.basename(e)); 
            if m: n, v = m.groups()
        if n: inst.setdefault(canonicalize_name(n), (v, site))
env = {"platform_machine":"armv6l","python_version":"3.9","python_full_version":"3.9.2","sys_platform":"linux",
       "platform_system":"Linux","os_name":"posix","implementation_name":"cpython","platform_python_implementation":"CPython","extra":""}
bad = 0
for raw in open(reqfile):
    line = re.sub(r"\s+#.*$", "", raw.strip())
    if not line or line.startswith(("#","-")): continue
    try: r = Requirement(line)
    except Exception as ex: print(f"    ??  cannot parse: {line} ({ex})"); continue
    if r.marker and not r.marker.evaluate(env): continue
    key = canonicalize_name(r.name)
    if key not in inst:
        print(f"    MISSING   {r.name}  (need {r.url or str(r.specifier) or 'any'})"); bad += 1; continue
    v, site = inst[key]
    if r.url: print(f"    ok        {r.name} {v} (direct URL, presence only)"); continue
    try: good = r.specifier.contains(Version(v), prereleases=True)
    except InvalidVersion: good = True
    if good: print(f"    ok        {r.name} {v}  [{r.specifier or 'any'}]")
    else: print(f"    OUTDATED  {r.name} {v}  need {r.specifier}  ({site})"); bad += 1
sys.exit(1 if bad else 0)
PY
}

# ---------------------------------------------------------------- check mode
run_checks() {
  info "offline dependency check (rootfs_pip_check.py)"
  if [[ -f $REPO/builder/tools/rootfs_pip_check.py ]]; then
    python3 "$REPO/builder/tools/rootfs_pip_check.py" --root "$MNT" || return 1
  else warn "builder/tools/rootfs_pip_check.py not in repo, skipped"; fi
}
if (( CHECK )); then
  info "CHECK ONLY - working copy will be deleted"
  for f in usr/local/bin/pwnagotchi usr/local/bin/pwnygen usr/local/bin/bettercap usr/local/bin/pwngrid \
           etc/systemd/system/pwnagotchi.service etc/pwnagotchi/config.toml; do
    [[ -e $MNT/$f ]] && ok "$f" || warn "missing: $f"
  done
  find "$SITE" -maxdepth 1 \( -iname 'torch*' -o -iname 'stable_baselines3*' -o -iname 'prctl*' -o -iname 'pwnagotchi*' \) \
    -printf '    %f\n' | sort
  [[ -d $MNT/usr/lib/python3/dist-packages/prctl.py || -e $MNT/usr/lib/python3/dist-packages/prctl.py ]] \
    && ok "prctl (apt) present" || warn "prctl not found in apt dist-packages (plugins/__init__.py imports it)"
  run_checks || warn "dependency check reported problems (see above)"
  info "requirements.txt vs image (what pip would have to install/upgrade)"
  req_check || warn "image does not satisfy requirements.txt yet - the patch run will install/upgrade the items above (needs internet)"
  unmount_all; losetup -d "$LOOP"; LOOP=""; rm -f "$PART"
  exit 0
fi

# ---------------------------------------------------------------- backup
info "backing up replaced files"
BK="$OUT/${NAME}.backup-$(date +%Y%m%d-%H%M%S).tar"
items=()
for f in "$SITE_REL"/pwnagotchi "$SITE_REL"/pwnagotchi-*.dist-info "$SITE_REL"/pwnagotchi-*.egg-info \
         usr/local/bin/pwnagotchi usr/local/bin/pwnygen; do
  for g in "$MNT"/$f; do [[ -e $g ]] && items+=("${g#"$MNT"/}"); done
done
tar -C "$MNT" -cpf "$BK" "${items[@]}"
ok "$BK"

# ---------------------------------------------------------------- patch files
info "replacing pwnagotchi package and binaries"
if (( ! NOCHROOT )); then
  chroot_setup
  cr python3 -m pip uninstall -y pwnagotchi >/dev/null 2>&1 || true   # drop stale dist-info / entry points
fi
rm -rf "$SITE/pwnagotchi"
rsync -a --chown=root:root --exclude '__pycache__' --exclude '*.pyc' "$REPO/pwnagotchi/" "$SITE/pwnagotchi/"
install -D -m 0755 -o root -g root "$REPO/bin/pwnagotchi" "$MNT/usr/local/bin/pwnagotchi"
install -D -m 0755 -o root -g root "$REPO/bin/pwnygen"    "$MNT/usr/local/bin/pwnygen"
ok "package + /usr/local/bin/{pwnagotchi,pwnygen}"

if (( SYNC )) && [[ -d $REPO/builder/data ]]; then
  info "syncing builder/data -> /"
  rsync -rlpt --chown=root:root --exclude 'etc/dhcpcd.conf.txt' --exclude 'etc/network/interfaces.d/**' \
        "$REPO/builder/data/" "$MNT/"
  chmod 0755 "$MNT"/usr/bin/{bettercap-launcher,pwnagotchi-launcher,pwnlib,monstart,monstop,hdmion,hdmioff,decryption-webserver} 2>/dev/null || true
fi

# ---------------------------------------------------------------- python deps
if (( ! NOCHROOT )); then
  info "python under emulation"
  cr python3 -c 'import platform,sys; print("    ", sys.version.split()[0], platform.machine())'
  grep -qs piwheels "$MNT/etc/pip.conf" 2>/dev/null || \
    printf '[global]\nextra-index-url=https://www.piwheels.org/simple\n' >> "$MNT/etc/pip.conf"

  # direct-URL armv6l wheels (torch/torchvision) first, only if missing
  mapfile -t WHEELS < <(sed -nE 's/^([A-Za-z0-9_.-]+) @ (https?:[^ ;]+).*armv6l.*/\1 \2/p' "$REPO/requirements.txt")
  for w in "${WHEELS[@]}"; do
    pkg=${w%% *}; url=${w#* }
    if cr python3 -m pip show -q "$pkg" >/dev/null 2>&1; then ok "$pkg already installed, skipping"
    else info "wheel: ${url##*/}"; cr python3 -m pip install --no-cache-dir --no-deps "$url"; fi
  done

  info "pip install -r requirements.txt"
  grep -vE '^[A-Za-z0-9_.-]+ @ ' "$REPO/requirements.txt" > "$MNT/tmp/pwn-req.txt"
  cr python3 -m pip install --no-cache-dir --prefer-binary -r /tmp/pwn-req.txt

  info "requirements.txt vs image after pip"
  req_check || { rc=$?; (( rc == 2 )) || die "requirements are still not satisfied after pip install"; }

  info "byte-compiling the package with the image's Python 3.9"
  cr python3 -m compileall -q "/$SITE_REL/pwnagotchi" || die "syntax error under Python 3.9 (see above)"
fi

# ---------------------------------------------------------------- verify
info "verification"
for f in usr/local/bin/pwnagotchi usr/local/bin/pwnygen; do
  [[ -x $MNT/$f ]] && ok "$f" || die "$f missing or not executable"
done
head -1 "$MNT/usr/local/bin/pwnagotchi" | grep -q '^#!/usr/bin/python3$' || warn "unexpected shebang in pwnagotchi"
run_checks || die "dependency check failed"
if (( ! NOCHROOT )); then
  GOT=$(cr python3 -c 'import pwnagotchi; print(pwnagotchi.__version__)' 2>/dev/null | tail -1 || true)
  [[ $GOT == "$NEW_VER" ]] && ok "import pwnagotchi -> $GOT" || warn "import test returned '${GOT:-nothing}' (expected $NEW_VER)"
fi
[[ -f $MNT/etc/pwnagotchi/config.toml ]] && ok "user config /etc/pwnagotchi/config.toml untouched"

# ---------------------------------------------------------------- finish
info "unmounting and checking the filesystem"
sync
unmount_all
e2fsck -fn "${LOOP}p${ROOT_PART}" || die "e2fsck reports errors - NOT finalising"
losetup -d "$LOOP"; LOOP=""
rmdir "$MNT" 2>/dev/null || true; MNT=""

mv "$PART" "$FINAL"; PART=""
if (( XZ )); then
  info "compressing"
  xz -T0 -6 -f "$FINAL"
  FINAL="$FINAL.xz"
fi
( cd "$OUT" && sha256sum "$(basename "$FINAL")" > "$(basename "$FINAL").sha256" )
ok "$FINAL"
ok "$(cat "$FINAL.sha256")"
echo
echo "Flash:  xzcat '$FINAL' | sudo dd of=/dev/sdX bs=4M conv=fsync status=progress   (or Raspberry Pi Imager)"
echo "Rollback files: $BK"
