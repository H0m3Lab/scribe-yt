#!/usr/bin/env bash
# Scribe-YT: installs the GPU worker on a Linux PC with systemd (by H0m3Lab). Run it again to update in place.
#
#   sudo bash deploy/setup-linux.sh --url https://scribe.example.org --save-dir /home/me/MyDrive/Scribe-YT [--dir /opt/scribe-yt]
# It asks for the worker token (hidden). For scripts: put it in the environment variable SCRIBE_YT_WORKER_TOKEN.
#
# What it does:
#   1. Creates the low-rights account "scribe-yt-worker" (no login, no home folder).
#   2. Installs its own Python 3.12 (uv, checked by SHA-256), and the exact package versions of
#      worker-constraints.txt.
#   3. Copies the worker, checks that it can use the graphics card, and starts the service scribe-yt-worker.service.
# Everything is in --dir; outside it only the account, the links to the services in /etc/systemd/system, and the write
# right of that account's group on --save-dir. The worker can write only to work/, models/ and --save-dir, and sees
# nothing else of the folder --save-dir is in. The program, Python and the token file belong to root.
#
# Needs: systemd, curl, tar and the NVIDIA driver. About 6 GB with the speech models.
# Remove: systemctl disable --now scribe-yt-worker scribe-yt-worker-gpu; rm -r <dir>; userdel scribe-yt-worker
set -euo pipefail
umask 022
APP=scribe-yt; PFX=SCRIBE_YT; SAVE_NAME=Scribe-YT; LABEL="Scribe-YT GPU worker"
UV_VERSION=0.14.0; UV_SHA=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
SVC=$APP-worker; ACCOUNT=$APP-worker; HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
die() { echo "ERROR: $*" >&2; exit 1; }
# ---- the packages of this app, and how to see that they can use the card
packages() {
  # faster-whisper + the CUDA libraries it needs as packages: no CUDA install on the PC
  pip_i faster-whisper nvidia-cublas-cu12 nvidia-cudnn-cu12 av requests
}
CHECK="import sys; sys.path.insert(0,'@DIR@/worker'); import transcribe, ctranslate2, av, faster_whisper; transcribe.cuda_dlls(); assert ctranslate2.get_cuda_device_count() > 0, 'no graphics card'; print('ctranslate2', ctranslate2.__version__, 'OK')"

# --- Check the settings before anything is changed ---
URL=""; DIR=/opt/$APP; SAVE=""
while [ $# -gt 0 ]; do
  case "$1" in --url|--dir|--save-dir) [ $# -ge 2 ] || die "$1 needs a value";; *) die "unknown option $1";; esac
  case "$1" in --url) URL=${2%/};; --dir) DIR=${2%/};; --save-dir) SAVE=${2%/};; esac
  shift 2
done
# these values end up in the service file: only plain characters, so they can never add a line or an option to it
PLAIN='^(/[A-Za-z0-9_-][A-Za-z0-9._-]*)+$'
[[ "$URL" =~ ^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || die "--url must be an address like https://scribe.example.org"
[[ "$DIR" =~ $PLAIN ]] || die "--dir must be a full path with only letters, digits and . _ -"
[[ "$SAVE" =~ $PLAIN ]] || die "--save-dir must be a full path with only letters, digits and . _ -"
[ "$(basename "$SAVE")" = $SAVE_NAME ] || die "the folder in --save-dir must be called $SAVE_NAME (the web page shows that name)"
case "$SAVE/" in "$DIR/"*) die "--save-dir can't be inside --dir";; esac
case "$DIR/" in "$SAVE/"*) die "--dir can't be inside --save-dir";; esac
[ "$(id -u)" = 0 ] || die "run it as root (sudo)"
[ "$(uname -m)" = x86_64 ] || die "only for 64-bit Intel/AMD PCs"
for c in systemctl curl tar sha256sum useradd nvidia-smi nvidia-modprobe; do command -v $c >/dev/null || die "$c is missing"; done
MODPROBE=$(command -v nvidia-modprobe); SMI=$(command -v nvidia-smi)
[[ "$MODPROBE$SMI" =~ ^/[A-Za-z0-9/._-]+$ ]] || die "unexpected path of nvidia-modprobe or nvidia-smi"
"$MODPROBE" -u -c=0 || die "the graphics card's driver could not be loaded"
[ -f "$HERE/worker-constraints.txt" ] && [ -f "$HERE/../worker/worker.py" ] || die "run this from the deploy folder of the repository"
# root runs programs from --dir: nobody else may be able to change it or a folder above it
p=$DIR
while [ "$p" != / ]; do
  if [ -e "$p" ] || [ -L "$p" ]; then
    [ ! -L "$p" ] && [ -d "$p" ] || die "$p is a link or not a folder"
    [ "$(stat -c %u "$p")" = 0 ] && [ $((8#$(stat -c %a "$p") & 8#22)) = 0 ] || die "$p can be changed by others than root. Make it root's (chown root:root, chmod go-w) or pick another --dir"
  fi
  p=$(dirname "$p")
done
for f in python venv worker uv; do
  if [ -e "$DIR/$f" ] || [ -L "$DIR/$f" ]; then [ "$(stat -c %u "$DIR/$f")" = 0 ] && [ ! -L "$DIR/$f" ] || die "$DIR/$f is not from this installer: pick another --dir"; fi
done
[ ! -L "$SAVE" ] && [ -d "$SAVE" ] || die "$SAVE doesn't exist yet: create it first (in a synced folder, so the files really sync)"
TOKEN_VAR=${PFX}_WORKER_TOKEN; TOKEN=${!TOKEN_VAR:-}; unset "$TOKEN_VAR"
# an update keeps the token it has
[ -n "$TOKEN" ] || [ ! -f "$DIR/worker.env" ] || TOKEN=$(sed -n "s/^${PFX}_WORKER_TOKEN=//p" "$DIR/worker.env")
if [ -z "$TOKEN" ] && [ -t 0 ]; then read -rsp "Worker token (same as the server's, hidden): " TOKEN; echo; fi
[[ "$TOKEN" =~ ^[A-Za-z0-9._~+/=-]{16,256}$ ]] || die "no usable worker token"

curl -fsS -m 15 -o /dev/null "$URL/api/status" || die "no answer from the server at $URL: is the address right?"

# --- Folders, account, Python ---
id $ACCOUNT >/dev/null 2>&1 || useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /sbin/nologin $ACCOUNT
mkdir -p "$DIR" "$DIR/work" "$DIR/models" "$DIR/save/$SAVE_NAME"
chown $ACCOUNT:$ACCOUNT "$DIR/work" "$DIR/models"; chmod 750 "$DIR/work" "$DIR/models"
TMP=$(mktemp -d "$DIR/setup.XXXXXX"); trap 'rm -rf "$TMP"' EXIT
# nothing from the caller's environment or home folder may choose packages, and nothing is left outside --dir
for v in $(compgen -e | grep -E '^(PYTHON|PIP_|UV_)|(_PROXY|_proxy)$|^(SSL_CERT|REQUESTS_CA|CURL_CA)' || true); do unset "$v"; done
export HOME=$TMP TMPDIR=$TMP UV_NO_CONFIG=1 UV_CACHE_DIR=$TMP/cache UV_PYTHON_INSTALL_DIR=$DIR/python UV_LINK_MODE=copy UV_PYTHON_PREFERENCE=only-managed
if ! "$DIR/uv" --version 2>/dev/null | grep -q "^uv $UV_VERSION"; then
  curl -fsSL "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" -o "$TMP/uv.tgz"
  echo "$UV_SHA  $TMP/uv.tgz" | sha256sum -c --quiet || die "the download of uv has the wrong checksum"
  tar -C "$TMP" --no-same-owner --strip-components=1 -xzf "$TMP/uv.tgz"; install -m 755 "$TMP/uv" "$DIR/uv"
fi
PY=$DIR/venv/bin/python
# --no-build: ready-made packages only, so no package runs its own build script as root
pip_i() { "$DIR/uv" pip install --quiet --no-build --python "$PY" -c "$HERE/worker-constraints.txt" "$@"; }
if [ ! -x "$PY" ]; then echo "Installing Python 3.12..."; "$DIR/uv" venv --quiet --python 3.12 "$DIR/venv"; fi
systemctl stop $SVC 2>/dev/null || true      # never change packages under a running job; the server hands that job out again
echo "Installing the packages (several GB, this takes a few minutes)..."
packages
mkdir -p "$DIR/worker"; install -m 644 "$HERE"/../worker/*.py "$DIR/worker/"
chmod -R go-w "$DIR/venv" "$DIR/python" "$DIR/worker"

# --- Settings: the token is readable by root only, systemd hands it to the worker in its environment ---
# Extra settings (see worker.env.example) go into extra.env, which this script never overwrites.
(umask 077; printf '%s_URL=%s\n%s_WORKER_TOKEN=%s\n' $PFX "$URL" $PFX "$TOKEN" > "$TMP/worker.env"); mv -f "$TMP/worker.env" "$DIR/worker.env"; unset TOKEN
# The finished files: the worker's group may add files to this one folder. +t = it can change or delete only its own.
# Through a handle that refuses a link, so a folder swapped for a link never gets other files opened up.
cat > "$DIR/share-folder.py" <<'EOP'
# Written by setup-linux.sh. Root runs it at every start of the service, because a sync app may have made the folder again.
import grp, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
os.fchown(fd, -1, grp.getgrnam(sys.argv[2]).gr_gid)
os.fchmod(fd, (os.fstat(fd).st_mode & 0o7777) | 0o1070)
EOP
BASE=$(readlink -f "$PY")      # the plain Python: nothing of the installed packages runs as root
"$BASE" -I -S "$DIR/share-folder.py" "$SAVE" $ACCOUNT

# --- Services ---
# One list of limits for the service and for the check below, so the check proves what the service will do.
LIMITS='NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=tmpfs
PrivateTmp=yes
LimitCORE=0
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
LockPersonality=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
DevicePolicy=closed
DeviceAllow=char-nvidia* rw'
LIMITS="$LIMITS
ReadWritePaths=$DIR/work $DIR/models
TemporaryFileSystem=$(dirname "$SAVE"):ro
BindPaths=$SAVE:$DIR/save/$SAVE_NAME
Environment=HOME=$DIR/work TMPDIR=$DIR/work PATH=$(dirname "$SMI"):/usr/local/bin:/usr/bin:/bin"
# some systems (Gentoo) open the card only to a group such as "video"; the device limits above keep that group's other devices closed
if [ $((8#$(stat -c %a /dev/nvidia0 2>/dev/null || echo 666) & 6)) != 6 ]; then
  GRP=$(stat -c %G /dev/nvidia0)
  [[ "$GRP" =~ ^[a-z_][a-z0-9_-]*$ ]] && [ "$GRP" != root ] || die "/dev/nvidia0 is open to root only: the worker could not use the card"
  LIMITS="$LIMITS
SupplementaryGroups=$GRP"
fi
# A unit of its own: systemd fixes the list of allowed devices when the worker starts, so the card's compute device
# (nvidia-uvm, often not loaded after a restart) must exist before that
cat > "$DIR/$SVC-gpu.service" <<EOT
# Written by setup-linux.sh: makes the graphics card's compute device available to $SVC.service
[Unit]
Description=Graphics card for the $LABEL
RequiresMountsFor=$DIR $SAVE

[Service]
Type=oneshot
# the worker may never be led to another folder by a link in place of its save folder
ExecStartPre=/bin/sh -c 'test -d $SAVE && test "\$\$(realpath -e $SAVE)" = "$(realpath -e "$SAVE")"'
ExecStartPre=$BASE -I -S $DIR/share-folder.py $SAVE $ACCOUNT
ExecStart=$MODPROBE -u -c=0
EOT
cat > "$DIR/$SVC.service" <<EOT
# Written by setup-linux.sh
[Unit]
Description=$LABEL
Wants=network-online.target
Requires=$SVC-gpu.service
After=network-online.target $SVC-gpu.service
RequiresMountsFor=$DIR $SAVE
StartLimitIntervalSec=0

[Service]
User=$ACCOUNT
Group=$ACCOUNT
EnvironmentFile=$DIR/worker.env
EnvironmentFile=-$DIR/extra.env
Environment=${PFX}_ROOT=$DIR
WorkingDirectory=$DIR/worker
ExecStart=$PY -E -s -X utf8 -u $DIR/worker/worker.py
Restart=always
RestartSec=60
Nice=5
$LIMITS

[Install]
WantedBy=multi-user.target
EOT
systemctl link --quiet --force "$DIR/$SVC-gpu.service"
systemctl enable --quiet --force "$DIR/$SVC.service" || die "systemd did not accept $DIR/$SVC.service"
systemctl daemon-reload; systemctl start $SVC-gpu.service || die "the graphics card's driver could not be loaded"

# --- Check with the account and limits of the service, then (re)start ---
PROPS=(); while read -r l; do PROPS+=(-p "$l"); done <<< "$LIMITS"
run_as() { systemd-run --quiet --wait --pipe --collect -p User=$ACCOUNT -p Group=$ACCOUNT "${PROPS[@]}" "$@"; }
run_as "$PY" -E -s -c "${CHECK//@DIR@/$DIR}" || die "the packages can't use the graphics card. The service is stopped"
run_as /bin/sh -c "nvidia-smi --query-gpu=memory.free --format=csv,noheader" || die "the worker can't read the graphics card's free memory"
run_as /bin/sh -c "t=$DIR/save/$SAVE_NAME/.$SVC-check; rm -f \$t \$t.2; : > \$t && ln \$t \$t.2 && rm \$t \$t.2" || die "the worker can't save in $SAVE (it needs a disk format with hard links, such as ext4)"
run_as /bin/sh -c "test -z \"\$(ls -A $(dirname "$SAVE") 2>/dev/null)\"" || die "the worker can see the other files next to $SAVE"
systemctl restart $SVC; sleep 6
systemctl is-active --quiet $SVC || die "the worker did not stay running: journalctl -u $SVC"
journalctl -u $SVC -n 3 -o cat --no-pager
echo "$LABEL installed and started. Log: journalctl -u $SVC"
