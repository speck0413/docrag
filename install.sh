#!/usr/bin/env bash
# Install the docrag server into a folder you own, without sudo.
# Whatever needs root is written to IT-REQUEST.txt in that folder for your IT team.
#
#   ./install.sh --check /data/docrag    report what is missing; change nothing
#   ./install.sh /data/docrag            install, then print the IT request
#
# Options: --reader-only (no writer: a read-only server), --docmill PATH (convert with this docmill instead of
#          the bundle's; the linux-x86_64 bundle carries none), --allow-upload (accept uploads from clients;
#          off by default), --host ADDR (default 127.0.0.1), --port N (default 8321),
#          --service user|system (default user).
# Run it again from a newer bundle to upgrade, with the service and writers stopped. It reuses the choices
# above and keeps env.sh, start.sh and docrag.toml as you edited them. Upgrading a 0.4 install removes the
# Python writer install.sh put there (venv/, bin/docrag-ingest) and never touches the store.
set -euo pipefail
umask 027  # documents can be private: nothing here is world-readable
args=("$@")

usage() { sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }
fail() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

check=0 reader_only='' host='' port='' service='' folder='' docmill='' upload=''
while [ $# -gt 0 ]; do
  case "$1" in
    --check) check=1 ;;
    --reader-only) reader_only=1 ;;
    --allow-upload) upload=true ;;
    --docmill) [ $# -ge 2 ] || fail "Pass the docmill executable after --docmill, for example --docmill /opt/docmill/docmill."; docmill=$2; shift ;;
    --host) [ $# -ge 2 ] || fail "Pass an address after --host, for example --host 0.0.0.0."; host=$2; shift ;;
    --port) [ $# -ge 2 ] || fail "Pass a number after --port, for example --port 8321."; port=$2; shift ;;
    --service) [ $# -ge 2 ] || fail "Pass user or system after --service."; service=$2; shift ;;
    -h|--help) usage ;;
    -*) fail "Unknown option $1. Run ./install.sh --help for the options." ;;
    *) [ -z "$folder" ] || fail "Pass one install folder, not '$folder' and '$1'."; folder=$1 ;;
  esac
  shift
done
[ -n "$folder" ] || fail "Pass the install folder, for example ./install.sh /data/docrag."
[ "$(id -u)" != 0 ] || fail "Run install.sh as the account that will run docrag, not as root. It lists the few steps that need root for IT."
plain_path() {  # paths end up in systemd units, TOML and shell scripts, so keep them plain
  case "$2" in *[!A-Za-z0-9._/@+-]*) fail "Choose a $1 path made of letters, digits and . _ - + @ / only (no spaces or quotes), not '$2'." ;; esac
}
folder=$(realpath -m -- "$folder")
plain_path folder "$folder"
[ "$folder" != / ] || fail "Choose a folder for docrag, not /."

foreign_files() {  # true if the folder holds anything but what an interrupted first install.sh leaves
  local entry
  for entry in "$1"/* "$1"/.[!.]* "$1"/..?*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    case "${entry##*/}" in .install.lock|.install.running|.docrag-install.tmp) ;; *) return 0 ;; esac
  done
  return 1
}
# A folder install.sh made remembers its choices; a re-run reuses them and refuses to change them silently.
state="$folder/.docrag-install"
if [ -e "$folder" ] && { [ ! -r "$folder" ] || [ ! -x "$folder" ]; }; then
  fail "$folder can't be listed, so install.sh can't tell what is in it. Choose a folder you can read, or ask IT to fix its permissions."
fi

# --- An earlier run that stopped part-way ---------------------------------------------------
# Programs are switched in one all-or-nothing step: new ones are staged in .upgrade/new and the current ones kept
# in .upgrade/prev until the switch-over is recorded as committed. An unfinished step is settled first, under
# the lock and before this version's own checks, so nothing this run refuses can leave the old programs out.
up="$folder/.upgrade"
venv="$folder/venv"
programs="docrag libonnxruntime.so.1 libpdfium.so docrag-ingest docmill"
restore() {  # put back the previous programs exactly as they were; safe to repeat
  for name in $programs; do
    if [ "$up/prev/$name" -ef "$folder/bin/$name" ]; then rm -f "$up/prev/$name"  # never replaced
    elif [ -e "$up/prev/$name" ]; then mv -f "$up/prev/$name" "$folder/bin/$name"
    elif [ -e "$up/absent/$name" ]; then rm -f "$folder/bin/$name"; fi
  done
  if [ "$up/prev/record" -ef "$state" ]; then rm -f "$up/prev/record"  # never replaced
  elif [ -e "$up/prev/record" ]; then mv -f "$up/prev/record" "$state"; fi
  if [ -e "$up/prev/venv" ]; then rm -rf "$venv"; mv "$up/prev/venv" "$venv"
  elif [ -e "$up/absent/venv" ]; then rm -rf "$venv"; fi
  if [ -e "$up/prev/docling-models" ]; then rm -rf "$folder/bin/docling-models"; mv "$up/prev/docling-models" "$folder/bin/docling-models"
  elif [ -e "$up/absent/docling-models" ]; then rm -rf "$folder/bin/docling-models"; fi
  if [ -e "$up/prev/docrag.toml" ]; then mv -f "$up/prev/docrag.toml" "$folder/docrag.toml"; fi  # before 0.4's keys came out
  if [ -e "$up/prev/env.sh" ]; then mv -f "$up/prev/env.sh" "$folder/env.sh"; fi  # before its 0.4 comment was updated
  rm -rf "$up"
}
locked=
take_lock() {  # one install.sh at a time per folder; the lock file stays, the OS releases the lock at exit
  [ -z "$locked" ] || return 0
  if command -v flock >/dev/null 2>&1; then
    exec 9>> "$folder/.install.lock"
    flock -n 9 || fail "Another install.sh is working on $folder. Wait for it to finish, then run this again."
  else
    mkdir "$folder/.install.running" 2>/dev/null \
      || fail "Another install.sh is working on $folder (or one was killed: then remove $folder/.install.running)."
    trap 'rmdir "$folder/.install.running"' EXIT
  fi
  locked=1
}
settle() {  # finish or undo an earlier run's switch-over; only ever under the lock, in a folder with our record
  rm -rf "$folder/.upgrade.done"  # a committed upgrade whose cleanup was cut short: only leftovers
  if [ -e "$up/committed" ]; then mv "$up" "$folder/.upgrade.done"; rm -rf "$folder/.upgrade.done"
  elif [ -d "$up" ]; then restore; echo "An earlier install stopped part-way; put the previous version back."; fi
}
state_seen=$(cat "$state" 2>/dev/null || true)  # checked again under the lock, in case another run changed it
if [ -f "$state" ]; then
  for key in folder mode host port service upload; do
    grep -q "^$key=." "$state" || fail "$state is damaged (no $key). Restore it or install into a new folder."
  done
  was_folder='' was_mode='' was_upload='' was_service='' was_finished=''  # filled from the record below
  while IFS='=' read -r key value; do
    case "$key" in
      folder|mode|host|port|service|docmill|upload|finished) printf -v "was_$key" '%s' "$value" ;;
    esac
  done < "$state"
  [ "$was_folder" = "$folder" ] || fail "$folder is a copy of the install in $was_folder, and its files still point there. Install into $folder fresh instead."
  # 0.4 recorded its Python writer as full (Docling) or docmill, and 0.5.0 test builds as rust: all are the writer now.
  case "$was_mode:$was_upload:$was_service" in
    writer:true:user|writer:true:system|writer:false:user|writer:false:system|reader:false:user|reader:false:system) ;;
    full:true:*|full:false:*|docmill:true:*|docmill:false:*|rust:true:*|rust:false:*) ;;
    *) fail "$state is damaged (mode=$was_mode, upload=$was_upload, service=$was_service). Restore it or install into a new folder." ;;
  esac
  case "$was_service" in user|system) ;; *) fail "$state is damaged (service=$was_service). Restore it or install into a new folder." ;; esac
  case "$was_mode" in docmill|rust|writer) [ -n "${was_docmill:-}" ] || fail "$state is damaged ($was_mode mode without a docmill path). Restore it or install into a new folder." ;; esac
  python_mode=; case "$was_mode" in full|docmill) python_mode=$was_mode ;; esac  # a 0.4 install with its Python writer
  case "$was_mode" in full|docmill|rust) was_mode=writer ;; esac
  differs() {  # option name, value given, value recorded, how to change it
    [ -z "$2" ] || [ "$2" = "$3" ] || fail "$folder was installed with $1 ${3:-unset}. ${4:-Edit start.sh or docrag.toml to change it, or install into a new folder.}"
  }
  given_mode=; [ -z "$docmill" ] || given_mode=writer; [ "$reader_only" != 1 ] || given_mode=reader
  [ -z "$docmill" ] || docmill=$(realpath -m -- "$docmill")
  differs "mode" "$given_mode" "${was_mode:-}"
  differs "--host" "$host" "${was_host:-}"; differs "--port" "$port" "${was_port:-}"
  differs "--service" "$service" "${was_service:-}" "To switch between a user and a system service, install into a new folder."
  # --docmill may point somewhere new (docmill moved or was upgraded); the mode itself can't change.
  docmill_moved=; [ -z "$docmill" ] || [ "$docmill" = "${was_docmill:-}" ] || docmill_moved=1
  differs "--allow-upload" "$upload" "${was_upload:-}"
  reader_only=0; [ "${was_mode:-}" != reader ] || reader_only=1
  host=${was_host:-127.0.0.1} port=${was_port:-8321} service=${was_service:-user}
  docmill=${docmill:-${was_docmill:-}} upload=${was_upload:-false}
elif [ -e "$folder" ] && { [ ! -d "$folder" ] || foreign_files "$folder"; }; then
  fail "$folder already holds files that install.sh didn't put there. Choose a new or empty folder."
fi
# A first install is one whose programs were never installed: a new folder, or a first run that stopped before
# installing them (its record says finished=no). Only a first install creates the store.
first=1; [ -z "$state_seen" ] || [ "${was_finished:-}" = no ] || first=0
python_mode=${python_mode:-} reader_only=${reader_only:-0} host=${host:-127.0.0.1} port=${port:-8321} service=${service:-user} upload=${upload:-false}
refuse_if_busy() {  # an upgrade (or settling one) needs nothing of this install running
  [ -e "$folder/bin/docrag" ] || [ -e "$up" ] || return 0
  if [ ! -d "${DOCRAG_SYSTEMD_RUN:-/run/systemd/system}" ]; then active=inactive  # not booted with systemd (a container): no service runs
  elif [ "$service" = user ]; then active=$(systemctl --user is-active docrag.service 2>/dev/null) || true
  else active=$(systemctl is-active docrag.service 2>/dev/null) || true; fi
  case "$active" in
    inactive|failed) ;;  # only a confirmed stop counts
    '') fail "Couldn't ask systemd whether the docrag service is running. Log in as $(id -un) over SSH (su and sudo -iu don't start a user service manager), then run install.sh again." ;;
    *) fail "The docrag service is $active. Stop it first ($([ "$service" = user ] && echo 'systemctl --user' || echo 'sudo systemctl') stop docrag.service), then run install.sh again." ;;
  esac
  # A program from the folder shows up by its command line, by the files it has mapped (the reader, libraries in
  # the venv), or, when started with a relative path, by its command line and working folder together.
  # Test grep's output, not its status: a process ending during the scan makes grep exit 2 even after a match.
  # What started install.sh doesn't count: its command line may name docrag (ssh host "…/bin/docrag …; ./install.sh").
  own=' ' pid=$$
  while [ "${pid:-0}" -gt 1 ]; do
    own+="$pid "
    pid=$(awk '/^PPid:/ {print $2}' "/proc/$pid/status" 2>/dev/null) || pid=0
  done
  procs=()
  for proc in /proc/[0-9]*; do
    case "$own" in *" ${proc#/proc/} "*) ;; *) procs+=("$proc") ;; esac
  done
  [ ${#procs[@]} -gt 0 ] || return 0
  busy=$(grep -alsF -e "$folder/venv/" -e "$folder/bin/docrag" "${procs[@]/%//cmdline}" 2>/dev/null || true)  # -a: NUL-separated
  [ -n "$busy" ] || busy=$(grep -lsF -e "$folder/venv/" -e "$folder/bin/" "${procs[@]/%//maps}" 2>/dev/null || true)
  if [ -z "$busy" ]; then
    for proc in "${procs[@]}"; do
      { mapfile -d '' words < "$proc/cmdline"; } 2>/dev/null || continue
      case "${words[*]:-}" in *bin/docrag*|*venv/bin/*) ;; *) continue ;; esac
      case "$(readlink "$proc/cwd" 2>/dev/null)" in "$folder"|"$folder"/*) busy=$proc; break ;; esac
    done
  fi
  if [ -n "$busy" ]; then
    busy=$(grep -oE '[0-9]+' <<< "$busy" | sort -nu | tr '\n' ' ')
    fail "docrag from $folder is still running (process ${busy% }): a server started with start.sh, docrag ingest, docrag add, docrag mcp (an open Claude Code session starts one) or a 0.4 docrag-ingest. Stop it or let it finish, then run install.sh again."
  fi
}
# An upgrade that stopped part-way is settled once the record is known good (not damaged, not a copy), under the
# lock and with nothing from the folder running, but before this version's own checks, which may refuse.
if [ "$check" = 0 ] && [ -n "$state_seen" ] && { [ -e "$up" ] || [ -e "$folder/.upgrade.done" ]; }; then
  take_lock
  refuse_if_busy
  settle
fi
case "$host" in ''|*[!A-Za-z0-9.:-]*) fail "--host must be an address such as 127.0.0.1 or 0.0.0.0, not '$host'." ;; esac
case "$port" in ''|*[!0-9]*) fail "--port must be a number from 1024 to 65535, not '$port'." ;; esac
[ "$port" -ge 1024 ] && [ "$port" -le 65535 ] || fail "--port must be from 1024 to 65535 so no root is needed, not $port."
case "$service" in user|system) ;; *) fail "--service must be user or system, not '$service'." ;; esac
if [ -n "$docmill" ]; then
  [ "$reader_only" = 0 ] || fail "--docmill is for the writer; leave out --reader-only."
  docmill=$(realpath -m -- "$docmill")
  plain_path docmill "$docmill"
  # bin/docmill is where install.sh puts the bundle's docmill, so the bundle's is checked below instead: a first
  # install that stopped before installing it has already recorded it.
  if [ "$docmill" != "$folder/bin/docmill" ] && { [ ! -f "$docmill" ] || [ ! -x "$docmill" ]; }; then
    fail "$docmill is not an executable file. Pass the path to your docmill program."
  fi
fi
[ "$reader_only" = 0 ] || [ "$upload" = false ] || fail "--allow-upload needs the writer; leave out --reader-only."
mode=writer; [ "$reader_only" = 0 ] || mode=reader

bundle=$(cd "$(dirname "$0")" && pwd)
[ -x "$bundle/docrag" ] || fail "Run install.sh from the extracted docrag bundle: $bundle/docrag is missing."
version=$("$bundle/docrag" --version 2>&1) && [ "${version%% *}" = docrag ] \
  || fail "The bundled docrag doesn't run on this machine: ${version:-no output}. Check that you have the right bundle."
version=${version#docrag }
# The writer converts with docmill: the operator's (--docmill) or, when the bundle carries one, the bundle's,
# installed as bin/docmill with the other programs.
bundled_docmill=0
if [ "$reader_only" = 0 ] && { [ -z "$docmill" ] || [ "$docmill" = "$folder/bin/docmill" ]; }; then
  [ -f "$bundle/docmill" ] && [ -x "$bundle/docmill" ] \
    || fail "The writer converts with docmill, and this bundle has none. Pass your docmill executable with --docmill PATH, or use the linux-x86_64-glibc bundle, which carries one."
  docmill=$folder/bin/docmill bundled_docmill=1
  [ -f "$bundle/docling-models.sums" ] && [ -d "$bundle/docling-parse-resources" ] \
    || fail "This bundle's docmill comes without docling-models.sums or docling-parse-resources. Extract the whole bundle and retry."
fi
# docmill's Docling models (layout and tables: about 360 MB to get, 390 MB unpacked) are one archive per release,
# checked against the SHA-256 the bundle pins and kept beside docmill in bin/docling-models with docling-parse's
# resources.
models_url=${DOCRAG_DOCLING_MODELS_URL:-https://github.com/speck0413/docrag/releases/download/v$version/docrag-$version-docling-models.tar.gz}
models_ok() {  # $1 holds exactly the files docling-models.sums names (and folders), each with its pinned SHA-256
  [ -d "$1" ] || return 1
  [ -z "$(cd "$1" && find . -path ./docling-parse-resources -prune -o ! -type f ! -type d -print)" ] || return 1
  [ "$(cd "$1" && find . -path ./docling-parse-resources -prune -o -type f -printf '%P\n' | sort)" \
    = "$(awk '{print $2}' "$bundle/docling-models.sums" | sort)" ] || return 1
  (cd "$1" && sha256sum --quiet --strict -c "$bundle/docling-models.sums") >/dev/null 2>&1
}
me=$(id -un) group=$(id -gn)
glibc_bundle=0; [ -f "$bundle/libonnxruntime.so.1" ] && glibc_bundle=1

missing=()   # problems this script cannot fix without root
it=()        # commands for IT, in order
notes=()     # things that work but deserve a look
# A docrag.toml without docmill_binary gets it below; one that names another docmill is the owner's to edit.
if [ -n "${docmill_moved:-}" ] && grep -q '^docmill_binary[[:space:]]*=' "$folder/docrag.toml" 2>/dev/null \
    && ! grep -qxF "docmill_binary = \"$docmill\"" "$folder/docrag.toml"; then
  notes+=("docmill is now $docmill. Set docmill_binary = \"$docmill\" in $folder/docrag.toml too, then restart the service.")
fi
need() { missing+=("$1"); [ -z "${2:-}" ] || it+=("$2"); }

# --- What this machine has -------------------------------------------------------------------
if [ "$(uname -s)" != Linux ] || [ "$(uname -m)" != x86_64 ]; then
  fail "This bundle is for 64-bit x86 Linux; this machine is $(uname -s) $(uname -m)."
fi
if [ "$glibc_bundle" = 1 ]; then
  have=$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print $2}')
  if [ -z "$have" ] || [ "$(printf '%s\n2.34\n' "$have" | sort -V | head -1)" != 2.34 ]; then
    fail "This bundle needs glibc 2.34 or later (Rocky/RHEL 9); this machine has ${have:-no glibc}. Use the docrag-*-linux-x86_64 bundle instead."
  fi
fi

probe=$folder
while [ ! -e "$probe" ]; do probe=$(dirname "$probe"); done
writable=1
if [ -d "$folder" ] && [ -w "$folder" ] && [ -x "$folder" ]; then
  :
elif [ ! -e "$folder" ] && [ -w "$probe" ] && [ -x "$probe" ]; then
  :
else
  writable=0
  need "Write access to $folder for $me." "sudo install -d -o $me -g $group -m 0750 $folder"
fi
avail_kb=$(df -Pk "$probe" | awk 'NR==2 {print $4}')
want_gb=$(( reader_only ? 1 : 2 ))
if [ "${avail_kb:-0}" -lt $(( want_gb * 1024 * 1024 )) ]; then
  notes+=("Only $(( ${avail_kb:-0} / 1024 / 1024 )) GB is free at $probe. Allow ${want_gb} GB for the programs and models, plus room for your documents.")
fi
mem_kb=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
if [ "$reader_only" = 0 ] && [ "${mem_kb:-0}" -lt $(( 8 * 1024 * 1024 )) ]; then
  notes+=("This machine has $(( ${mem_kb:-0} / 1024 / 1024 )) GB of RAM. Each conversion needs about 4 GB; lower max_conversions in docrag.toml to match.")
fi

unit="$folder/docrag.service"
bash_path=  # a system bash for the unit, not a conda or home-folder one
for candidate in /usr/bin/bash /bin/bash "$BASH"; do [ -x "$candidate" ] && { bash_path=$candidate; break; }; done
unit_text() {
  echo "[Unit]"
  echo "Description=docrag documentation server ($folder)"
  echo "RequiresMountsFor=$folder"
  echo "After=network-online.target"
  echo "Wants=network-online.target"
  echo
  echo "[Service]"
  [ "$service" = user ] || { echo "User=$me"; echo "Group=$group"; }
  echo "WorkingDirectory=$folder"
  echo "# bash runs start.sh, so start.sh can be edited without relabelling it for SELinux"
  echo "ExecStart=$bash_path $folder/start.sh"
  echo "Restart=on-failure"
  echo "RestartSec=10"
  echo "UMask=0027"
  echo "LimitNOFILE=4096"
  echo
  echo "[Install]"
  [ "$service" = user ] && echo "WantedBy=default.target" || echo "WantedBy=multi-user.target"
}
other=
if [ "$service" = user ]; then
  link="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/docrag.service"
  if [ -L "$link" ] || [ -e "$link" ]; then
    [ "$(readlink -m -- "$link")" = "$unit" ] || other="$link"
  elif systemctl --user cat docrag.service >/dev/null 2>&1; then
    other=$(systemctl --user cat docrag.service 2>/dev/null | grep '^Description=' || echo "docrag.service")
    case "$other" in *"($folder)") other= ;; esac
  fi
elif [ -e /etc/systemd/system/docrag.service ]; then
  grep -qxF "Description=docrag documentation server ($folder)" /etc/systemd/system/docrag.service \
    || other=/etc/systemd/system/docrag.service
fi
[ -z "$other" ] || fail "This machine already has a $service docrag.service that isn't this folder's ($other). Run one docrag service per account, or use --service $([ "$service" = user ] && echo system || echo user)."
user_bus=1
if [ "$service" = user ] && ! systemctl --user show-environment >/dev/null 2>&1; then
  user_bus=0
  need "A user service manager for $me. Log in as $me over SSH or at the console (su and sudo -iu don't start one)$([ -n "$state_seen" ] && echo ', or install into a new folder with --service system' || echo ', or use --service system')."
fi
if [ "$service" = user ]; then
  if [ "$(loginctl show-user "$me" -p Linger --value 2>/dev/null)" != yes ]; then
    it+=("sudo loginctl enable-linger $me")
    notes+=("Until IT enables lingering for $me, the service stops when $me logs out and doesn't start at boot.")
  fi
elif [ "$(unit_text)" != "$(cat /etc/systemd/system/docrag.service 2>/dev/null)" ]; then
  # IT writes the unit from this text, not from a file $me can change: it runs as $me, never root. It needs
  # nothing from the install, so it can go in the same request as the prerequisites.
  it+=("sudo tee /etc/systemd/system/docrag.service > /dev/null <<'UNIT'
$(unit_text)
UNIT"
       "sudo systemctl daemon-reload"
       "sudo systemctl enable docrag.service")
fi
sudoers=()  # for a system service: lets $me start, stop and restart it (and so upgrade) without IT each time
if [ "$service" = system ] && ! sudo -n -l /usr/bin/systemctl restart docrag.service >/dev/null 2>&1; then
  sudoers=("printf '%s\\n' '$me ALL=(root) NOPASSWD: /usr/bin/systemctl start docrag.service, /usr/bin/systemctl stop docrag.service, /usr/bin/systemctl restart docrag.service' | sudo tee /etc/sudoers.d/docrag > /dev/null && sudo chmod 0440 /etc/sudoers.d/docrag && sudo visudo -c")
fi
if [ -f "$folder/start.sh" ]; then  # a re-run keeps start.sh, so report what it actually uses
  host=$(grep -o -- '--host [A-Za-z0-9.:-]*' "$folder/start.sh" | tail -1 | cut -d' ' -f2) || true
  port=$(grep -o -- '--port [0-9]*' "$folder/start.sh" | tail -1 | cut -d' ' -f2) || true
  host=${host:-127.0.0.1} port=${port:-8321}
fi
firewall=()  # firewall steps for IT; they don't fail --check, because the port may be open some other way
case "$host" in 127.0.0.1|localhost|::1) ;; *)
  if command -v firewall-cmd >/dev/null 2>&1; then
    [ "$(firewall-cmd --query-port="$port/tcp" 2>/dev/null)" = yes ] \
      || firewall=("sudo firewall-cmd --permanent --add-port=$port/tcp" "sudo firewall-cmd --reload")
  elif command -v ufw >/dev/null 2>&1; then
    firewall=("sudo ufw allow $port/tcp")
  fi ;;
esac
# docmill draws PDF pages with docling-parse, which draws text in fonts a PDF doesn't embed with a host font. It
# takes DOCLING_PARSE_FALLBACK_FONT, then fonts in its resources' fonts/fallback, then any .ttf, .otf or .ttc in the
# host's font folders (its fixed DejaVu and Liberation paths are all under /usr/share/fonts).
packages="sudo dnf install -y"
if command -v apt-get >/dev/null 2>&1 && ! command -v dnf >/dev/null 2>&1; then packages="sudo apt-get install -y"; fi
font=()  # a font for IT; like the firewall it doesn't fail --check, because docmill runs without one
if [ "$reader_only" = 0 ]; then
  # DOCRAG_FONT_DIRS (for tests) replaces the system font folders: a list of plain paths, split on spaces
  # shellcheck disable=SC2206
  font_dirs=("$bundle/docling-parse-resources/fonts/fallback" ${DOCRAG_FONT_DIRS:-/usr/share/fonts /usr/local/share/fonts})
  [ -z "${XDG_DATA_HOME:-}" ] || font_dirs+=("$XDG_DATA_HOME/fonts")
  [ -z "${HOME:-}" ] || font_dirs+=("$HOME/.local/share/fonts" "$HOME/.fonts")
  have_font=0
  if [ -n "${DOCLING_PARSE_FALLBACK_FONT:-}" ] && [ -f "$DOCLING_PARSE_FALLBACK_FONT" ]; then have_font=1
  else
    for dir in "${font_dirs[@]}"; do
      [ -d "$dir" ] || continue
      [ -z "$(find "$dir" \( -type f -o -type l \) \( -iname '*.ttf' -o -iname '*.otf' -o -iname '*.ttc' \) -print -quit 2>/dev/null)" ] \
        || { have_font=1; break; }
    done
  fi
  if [ "$have_font" = 0 ]; then
    case "$packages" in *apt-get*) font=("$packages fonts-dejavu-core") ;; *) font=("$packages dejavu-sans-fonts") ;; esac
    notes+=("No font is installed where docmill looks (docling-parse's font folders). PDFs that don't embed their fonts then lose that text from the page images docmill reads for the layout, so headings can come out as plain text. IT can install one: ${font[0]}")
  fi
fi
required_it=${#it[@]}  # the sudoers rule, the firewall and a font are wanted, but the server can run without them
it+=(${sudoers[@]+"${sudoers[@]}"} ${firewall[@]+"${firewall[@]}"} ${font[@]+"${font[@]}"})
if [ "$reader_only" = 0 ] && [ "$glibc_bundle" = 1 ]; then
  notes+=("With search = true, the first index build downloads the small search model from huggingface.co. Behind a proxy, set HTTPS_PROXY in env.sh.")
fi
no_curl=0  # the models can't be downloaded: stop before anything changes, as for a folder that isn't writable
if [ "$bundled_docmill" = 1 ] && ! models_ok "$folder/bin/docling-models"; then
  command -v curl >/dev/null 2>&1 || { no_curl=1; need "curl, to download docmill's models." "$packages curl"; }
  notes+=("Installing gets docmill's models (about 360 MB, 390 MB unpacked) from $models_url. Behind a proxy, set HTTPS_PROXY before running install.sh; offline, set DOCRAG_DOCLING_MODELS_URL to a file:// copy of that file.")
fi
# A 0.4 install's Python writer: install.sh made venv/ and bin/docrag-ingest, so it removes them (kept until the
# upgrade commits). Anything else in their place is not ours and stays.
old_venv=0 old_wrapper=0
if [ -n "$python_mode" ]; then
  [ ! -f "$venv/pyvenv.cfg" ] || [ ! -e "$venv/bin/docrag-ingest" ] || old_venv=1
  ! grep -qxF "exec \"$folder/venv/bin/docrag-ingest\" \"\$@\"" "$folder/bin/docrag-ingest" 2>/dev/null || old_wrapper=1
  [ "$old_venv" = 1 ] || [ ! -e "$venv" ] || notes+=("$venv was kept: install.sh did not make it. Remove it yourself if nothing uses it.")
  [ "$old_wrapper" = 1 ] || [ ! -e "$folder/bin/docrag-ingest" ] || notes+=("$folder/bin/docrag-ingest was kept: install.sh did not write it. Remove it yourself if nothing uses it.")
fi
# docrag.toml keys of 0.4's writers that docrag now refuses: the lines install.sh wrote are removed on upgrade, and
# the writer gets its docmill_binary. Any other line naming those keys is yours to remove: the upgrade stops and says so.
# The search comment 0.4 wrote names its writer's index command; it now names docrag's, whatever search is set to.
toml="$folder/docrag.toml"
toml_edit=0
old_search='^search[[:space:]]*=.*# true once (you have built an index: bin/docrag-ingest index|the writer.s host has built an index \(docrag-ingest index\))$'
if [ -f "$toml" ]; then
  if grep -qxF "ingest_command = [\"$folder/bin/docrag-ingest\"]" "$toml" || grep -qE "$old_search" "$toml"; then toml_edit=1
  elif [ "$reader_only" = 0 ] && { grep -qxE 'converter = "docmill"|exporter = "rust"|indexer = "rust"|writer = "rust" +# bin/docrag writes the store itself: no Python' "$toml" \
      || ! grep -q '^docmill_binary[[:space:]]*=' "$toml"; }; then toml_edit=1; fi
fi
# env.sh's first line as 0.4 wrote it names the writer it removes; only that line is changed.
old_env_line="# Environment for the docrag service and for bin/docrag-ingest. Edit freely; install.sh keeps it."
env_line="# Environment for the docrag service and for docrag in your shell. Edit freely; install.sh keeps it."
env_edit=0; ! grep -qxF "$old_env_line" "$folder/env.sh" 2>/dev/null || env_edit=1

report() {
  printf '\ndocrag %s for %s, as %s in %s\n' "$version" \
    "$(case "$mode" in reader) echo 'reading only' ;; *) echo 'reading and writing' ;; esac)" "$me" "$folder"
  if [ ${#missing[@]} -eq 0 ]; then
    printf '\nNothing is missing.\n'
  else
    printf '\nMissing (needs root):\n'; printf '  - %s\n' "${missing[@]}"
  fi
  if [ ${#it[@]} -gt 0 ]; then
    printf '\nCommands for IT, in order:\n'; printf '  %s\n' "${it[@]}"
  fi
  if [ ${#notes[@]} -gt 0 ]; then
    printf '\nNotes:\n'; printf '  - %s\n' "${notes[@]}"
  fi
}

if [ "$check" = 1 ]; then
  report
  rest=(); for a in "${args[@]}"; do [ "$a" = --check ] || rest+=("$a"); done
  printf '\nNothing was changed (--check). To install, run: %s %s\n' "$0" "${rest[*]}"
  # Exit 0 only when nothing is missing and IT has nothing left to do; --check never goes on to install.
  [ ${#missing[@]} -eq 0 ] && [ "$required_it" -eq 0 ] && exit 0 || exit 1
fi
if [ "$writable" = 0 ] || [ "$no_curl" = 1 ]; then
  report
  printf '\nNothing was installed yet. Send the commands above to IT, then run this again, with the same options:\n  %s %s\n' "$0" "${args[*]}"
  exit 1
fi

# --- Install into the folder ------------------------------------------------------------------
mkdir -p "$folder"
take_lock
rm -f "$state.tmp"  # a record write that an earlier run didn't finish
if [ "$(cat "$state" 2>/dev/null || true)" != "$state_seen" ]; then
  fail "Another install.sh changed $folder while this one was checking it. Run this again to use what it installed."
fi
if [ -z "$state_seen" ] && foreign_files "$folder"; then
  fail "$folder already holds files that install.sh didn't put there. Choose a new or empty folder."
fi
refuse_if_busy
[ -z "$state_seen" ] || settle  # again under the lock, with nothing running: another run may have stopped since
record=$(printf 'folder=%s\nmode=%s\nhost=%s\nport=%s\nservice=%s\ndocmill=%s\nupload=%s' \
  "$folder" "$mode" "$host" "$port" "$service" "$docmill" "$upload")
write_record() { printf '%s\n' "$1" > "$state.tmp"; mv -f "$state.tmp" "$state"; }  # whole or not at all
# A first install writes its record now, marked unfinished, so a retry knows the folder and that it is still a first
# install; the programs' switch-over writes it whole. An upgrade changes it with the programs.
[ -n "$state_seen" ] || write_record "$record"$'\n'"finished=no"
mkdir -p "$folder/bin" "$folder/share" "$folder/cache"
# Only a first run makes room for its store (init makes the folders in it). A later run never recreates store
# folders, which could hide an unmounted disk.
[ "$first" = 0 ] || [ "$reader_only" = 1 ] || mkdir -p "$folder/store"
mkdir -p "$folder/tmp" && chmod 0700 "$folder/tmp"
for item in docs templates plugin; do  # share/ is replaced on every upgrade
  [ ! -d "$bundle/$item" ] || { rm -rf "${folder:?}/share/$item"; cp -R "$bundle/$item" "$folder/share/$item"; }
done

keep() {  # write a file only if it isn't there, so later edits survive upgrades; whole or not at all
  rm -f "$1.install-sh-tmp"  # a name only install.sh uses
  if [ -e "$1" ]; then printf 'Kept your %s\n' "$1"
  else cat > "$1.install-sh-tmp"; chmod "$2" "$1.install-sh-tmp"; mv "$1.install-sh-tmp" "$1"; printf 'Wrote %s\n' "$1"; fi
}

keep "$folder/env.sh" 0600 <<EOF
# Environment for the docrag service and for docrag in your shell. Edit freely; install.sh keeps it.
# Each line only fills in a value the caller hasn't set, so a job's own configuration and temporary
# folder always win.
export DOCRAG_CONFIG="\${DOCRAG_CONFIG:-$folder/docrag.toml}"
export PATH="$folder/bin:\$PATH"
export TMPDIR="\${TMPDIR:-$folder/tmp}"                # uploads and archives are unpacked here
export FASTEMBED_CACHE_PATH="\${FASTEMBED_CACHE_PATH:-$folder/cache/fastembed}"  # the search model
# export HTTPS_PROXY=http://proxy.example:8080
umask 027                                         # converted documents stay as private as the folder
EOF

keep "$folder/start.sh" 0750 <<EOF
#!/usr/bin/env bash
# The service runs this. Edit freely (address, port, extra flags); install.sh keeps it.
# Restart the service afterwards to apply changes.
set -eu
here=\$(cd "\$(dirname "\$(readlink -f "\$0")")" && pwd -P)
if [ "\$here" != "$folder" ]; then
  echo "start.sh: this belongs to the install in $folder, not \$here (a copy?). Run install.sh for \$here instead." >&2
  exit 1
fi
unset DOCRAG_CONFIG TMPDIR  # the server always uses this install's settings from env.sh, never the caller's
. "$folder/env.sh"
cd "$folder"
exec "$folder/bin/docrag" serve --host $host --port $port
EOF

converter=; [ "$reader_only" = 1 ] || converter="docmill_binary = \"$docmill\""
if [ "$glibc_bundle" = 0 ]; then search_line="search = false               # this build has no local search; the linux-x86_64-glibc bundle has it"
elif [ "$reader_only" = 1 ]; then search_line="search = false               # true once the writer's host has built an index (docrag index)"
else search_line="search = false               # true once you have built an index: bin/docrag index"; fi
keep "$folder/docrag.toml" 0640 <<EOF
# docrag server configuration. Every key is described in share/docs/DEPLOYMENT.md.
$(printf '%-29s' "allow_upload = $upload")# true: anyone who can reach the server may add documents (no logins)
$search_line
max_conversions = 4          # about 4 GB of RAM each for large PDFs
$converter

[paths]                      # relative to this file
md_dir = "store/md"
raw_dir = "store/raw"
archive_dir = "store/archive"
EOF

# --- Programs: one all-or-nothing step -----------------------------------------------------
# New programs are staged in .upgrade/new and the current ones are kept in .upgrade/prev, so until the switch-over
# is recorded as committed, any failure, interrupt or later run puts the whole previous set back: programs,
# libraries, models, a 0.4 Python writer and docrag.toml together.
rollback() {
  trap - ERR INT TERM HUP
  restore
  if [ "$first" = 1 ]; then
    echo "install.sh: the install did not finish, so docrag is not installed in $folder yet. Fix the problem above, then run install.sh again with the same options." >&2
  else
    echo "install.sh: the install did not finish; the previous version is still in place." >&2
  fi
  exit 1
}
trap rollback ERR INT TERM HUP
mkdir "$up" && mkdir "$up/new" "$up/prev" "$up/absent"  # always a fresh transaction, never another run's
# The checks below stay at top level: a failure inside a function would exit without the rollback.
cp "$bundle/docrag" "$up/new/docrag"
chmod 0755 "$up/new/docrag"
[ "$(sha256sum < "$bundle/docrag")" = "$(sha256sum < "$up/new/docrag")" ]
if [ "$glibc_bundle" = 1 ]; then
  cp "$bundle/libonnxruntime.so.1" "$up/new/libonnxruntime.so.1"
  chmod 0644 "$up/new/libonnxruntime.so.1"
  [ "$(sha256sum < "$bundle/libonnxruntime.so.1")" = "$(sha256sum < "$up/new/libonnxruntime.so.1")" ]
  cp "$bundle/libpdfium.so" "$up/new/libpdfium.so"  # pdfium, for the Rust writer's text inside PDF figures
  chmod 0644 "$up/new/libpdfium.so"
  [ "$(sha256sum < "$bundle/libpdfium.so")" = "$(sha256sum < "$up/new/libpdfium.so")" ]
fi
if [ "$bundled_docmill" = 1 ]; then
  cp "$bundle/docmill" "$up/new/docmill"
  chmod 0755 "$up/new/docmill"
  [ "$(sha256sum < "$bundle/docmill")" = "$(sha256sum < "$up/new/docmill")" ]
  models="$up/new/docling-models"
  mkdir "$models"
  if models_ok "$folder/bin/docling-models"; then  # the models this release pins are installed: link them
    while read -r _ name; do
      mkdir -p "$models/$(dirname "$name")"
      ln "$folder/bin/docling-models/$name" "$models/$name"
    done < "$bundle/docling-models.sums"
  else
    echo "Getting docmill's models (about 360 MB, 390 MB unpacked) from $models_url..."
    curl -fsSL --retry 3 -o "$up/models.tar.gz" "$models_url" \
      || { echo "install.sh: could not download $models_url. Check the network (or HTTPS_PROXY), or set DOCRAG_DOCLING_MODELS_URL to a copy of that file." >&2; false; }
    # Only files and folders, inside the folder: the archive is checked before anything is unpacked.
    [ -z "$(tar -tvzf "$up/models.tar.gz" | awk '$1 !~ /^[-d]/')" ]
    [ -z "$(tar -tzf "$up/models.tar.gz" | awk '/^\// || /(^|\/)\.\.(\/|$)/')" ]
    tar -xzf "$up/models.tar.gz" -C "$models" --no-same-owner --no-same-permissions
    rm -f "$up/models.tar.gz"
    models_ok "$models" \
      || { echo "install.sh: $models_url does not hold the models this release pins (docling-models.sums). Download it again." >&2; false; }
  fi
  cp -R "$bundle/docling-parse-resources" "$models/docling-parse-resources"
fi
[ "$("$up/new/docrag" --version 2>&1)" = "docrag $version" ]  # the staged reader runs
if [ "$(cat "$state")" != "$record" ]; then ln -f "$state" "$up/prev/record"; write_record "$record"; fi  # the link keeps the old record whole
# Keep the current programs: hard links leave them working where they are until the switch-over.
for name in $programs; do
  if [ -e "$folder/bin/$name" ]; then ln -f "$folder/bin/$name" "$up/prev/$name"; else touch "$up/absent/$name"; fi
done
if [ "$toml_edit" = 1 ]; then  # a copy for rollback, then the edited file replaces docrag.toml in one rename
  cp -p "$toml" "$up/prev/docrag.toml"
  { grep -vxF "ingest_command = [\"$folder/bin/docrag-ingest\"]" "$toml" \
      | grep -vxE 'converter = "docmill"|exporter = "rust"|indexer = "rust"|writer = "rust" +# bin/docrag writes the store itself: no Python' \
      | sed -e '/^search[[:space:]]*=/s|# true once you have built an index: bin/docrag-ingest index$|# true once you have built an index: bin/docrag index|' \
            -e "/^search[[:space:]]*=/s|# true once the writer's host has built an index (docrag-ingest index)\$|# true once the writer's host has built an index (docrag index)|" \
      | if [ "$reader_only" = 0 ] && ! grep -q '^docmill_binary[[:space:]]*=' "$toml"; then
          awk -v line="docmill_binary = \"$docmill\"" '!done && /^\[/ {print line; print ""; done=1} {print} END {if (!done) print line}'
        else cat; fi; } > "$up/docrag.toml"
  chmod --reference="$toml" "$up/docrag.toml"
  mv -f "$up/docrag.toml" "$toml"
fi
if [ "$env_edit" = 1 ]; then
  cp -p "$folder/env.sh" "$up/prev/env.sh"
  awk -v old="$old_env_line" -v new="$env_line" '$0 == old {print new; next} {print}' "$folder/env.sh" > "$up/env.sh"
  chmod --reference="$folder/env.sh" "$up/env.sh"
  mv -f "$up/env.sh" "$folder/env.sh"
fi
# This version must accept the configuration, or the server could not start: mcp reads it, then ends with its input.
if ! out=$("$up/new/docrag" --config "$toml" mcp 2>&1 < /dev/null); then
  echo "install.sh: docrag $version refuses $toml: ${out#docrag error: }" >&2
  false
fi
# Switch over, then commit. A failure before "committed" exists restores the whole previous set.
for name in $programs; do
  [ ! -e "$up/new/$name" ] || mv -f "$up/new/$name" "$folder/bin/$name"
done
if [ -e "$up/new/docling-models" ]; then  # a folder, kept whole in prev/ like the venv
  if [ -e "$folder/bin/docling-models" ]; then mv "$folder/bin/docling-models" "$up/prev/docling-models"; else touch "$up/absent/docling-models"; fi
  mv "$up/new/docling-models" "$folder/bin/docling-models"
fi
[ "$glibc_bundle" = 1 ] || rm -f "$folder/bin/libonnxruntime.so.1" "$folder/bin/libpdfium.so"  # left by a glibc bundle; kept in prev/
[ "$reader_only" = 1 ] || [ "$bundled_docmill" = 1 ] || rm -f "$folder/bin/docmill"  # the --docmill given now runs; kept in prev/
[ "$old_wrapper" = 0 ] || rm -f "$folder/bin/docrag-ingest"  # 0.4's Python writer; kept in prev/
if [ "$old_venv" = 1 ]; then mv "$venv" "$up/prev/venv"; fi
touch "$up/committed"
trap - ERR INT TERM HUP
# One rename takes the whole transaction out of reach of recovery before anything in it is deleted.
mv "$up" "$folder/.upgrade.done"
rm -rf "$folder/.upgrade.done"
# The first run has the writer create the folder's own store, so the service starts before the first document.
# A later run never creates one, because only the person at the machine can tell a store that was never made
# (a first install that stopped early) from one whose disk is not mounted. It prints the command instead.
store_problem=''
init_cmd="mkdir -p '$folder/store' && '$folder/bin/docrag' --config '$folder/docrag.toml' init"
init=("$folder/bin/docrag" --config "$folder/docrag.toml" init)
if [ "$reader_only" = 0 ] && [ "$first" = 1 ]; then
  if ! out=$(env -u DOCRAG_CONFIG "${init[@]}" --md "$folder/store/md" --raw "$folder/store/raw" \
      --archive "$folder/store/archive" 2>&1 >/dev/null); then
    out=${out##*$'\n'}
    out=${out#docrag error: }
    store_problem="Creating the store in $folder/store failed: $out Fix that, then run: $init_cmd"
  fi
elif [ "$reader_only" = 0 ] && [ ! -e "$folder/store/md/.docrag-owner" ] && grep -q '^md_dir = "store/md"' "$folder/docrag.toml"; then
  store_problem="$folder/store/md holds no docrag store. If the store's disk isn't mounted, mount it and run install.sh again. Only if this is a new store (a first install that stopped early, or a 0.4.1 install with no documents yet), create it with: $init_cmd"
fi
unit_text > "$unit"
if [ "$service" = user ] && [ "$user_bus" = 1 ]; then
  if ! out=$( { systemctl --user link "$unit" && systemctl --user daemon-reload && systemctl --user enable docrag.service; } 2>&1 ); then
    missing+=("docrag $version is installed, but registering the user service failed: ${out##*$'\n'} Log in as $me over SSH (not su) and run install.sh again.")
  fi
fi

# --- Tell IT and the owner what is left -------------------------------------------------------
{
  echo "docrag: request for IT"
  echo "$me installed the docrag documentation server in $folder on $(uname -n) without root."
  echo "It runs as $me, not root, on $host port $port. These steps need root:"
  echo
  if [ ${#it[@]} -eq 0 ]; then echo "  (none)"; else printf '  %s\n' "${it[@]}"; fi
  [ ${#missing[@]} -eq 0 ] || { echo; echo "Why:"; printf '  - %s\n' "${missing[@]}"; }
  [ ${#notes[@]} -eq 0 ] || { echo; echo "Notes:"; printf '  - %s\n' "${notes[@]}"; }
} > "$folder/IT-REQUEST.txt"

report
[ "$service" = user ] && ctl="systemctl --user" || ctl="sudo systemctl"
echo
echo "Next:"
[ ${#it[@]} -eq 0 ] || echo "  - Send $folder/IT-REQUEST.txt to IT."
[ -z "$store_problem" ] || echo "  - $store_problem"
if [ "$reader_only" = 0 ] && [ -e "$folder/store/md/.docrag-owner" ] && [ -z "$(ls "$folder/store/md" 2>/dev/null)" ]; then
  echo "  - Add documents (the service also starts on the empty store):"
  echo "     (. $folder/env.sh && docrag add manual.pdf --vendor acme --tool widget --version 1)"
elif [ "$reader_only" = 1 ]; then
  echo "  - Point md_dir, raw_dir and archive_dir in $folder/docrag.toml at the store a writer keeps elsewhere."
  echo "    If that store is on another mount, make the service wait for it with a drop-in, which upgrades keep:
       $([ "$service" = user ] && echo 'systemctl --user' || echo 'sudo systemctl') edit docrag.service   then add  [Unit]  RequiresMountsFor=/the/store"
fi
if [ ${#missing[@]} -gt 0 ]; then
  echo "  - Fix what is listed under Missing, then run install.sh again before starting the service."
fi
[ ${#missing[@]} -eq 0 ] && [ -z "$store_problem" ] || exit 1
echo "  - Start it:  $ctl start docrag.service   (logs: journalctl $([ "$service" = user ] && echo '--user ')-u docrag)"
case "$host" in 0.0.0.0) local_host=127.0.0.1 ;; ::) local_host='[::1]' ;; *:*) local_host="[$host]" ;; *) local_host=$host ;; esac
echo "    Check it:  curl http://$local_host:$port/v1/health"
echo "  For the CLI and plugin in your shell, add to your profile:  export PATH=\"$folder/bin:\$PATH\" DOCRAG_CONFIG=$folder/docrag.toml"
echo "  To change the address, port or environment, edit $folder/start.sh or env.sh and run: $ctl restart docrag.service"
