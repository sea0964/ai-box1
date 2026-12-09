#!/usr/bin/env bash
set -euo pipefail

state_dir=/run/aibox-nas-fixture
fixture_user=aiboxnasfixture
config_path="$state_dir/smb.conf"
smbd_pid=""

teardown() {
  local target_pid=""
  if [[ -n "$smbd_pid" ]]; then
    target_pid="$smbd_pid"
  elif [[ -f "$state_dir/smbd.pid" ]]; then
    target_pid="$(cat "$state_dir/smbd.pid")"
  fi
  if [[ -n "$target_pid" ]]; then
    kill -TERM "$target_pid" 2>/dev/null || true
    for _ in {1..50}; do
      kill -0 "$target_pid" 2>/dev/null || break
      sleep 0.1
    done
    kill -KILL "$target_pid" 2>/dev/null || true
  fi
  pkill -F "$state_dir/smbd.pid" 2>/dev/null || true
  smbpasswd -c "$config_path" -x "$fixture_user" >/dev/null 2>&1 || true
  userdel "$fixture_user" >/dev/null 2>&1 || true
  rm -rf -- "$state_dir"
}

trap teardown EXIT

[[ ${EUID} -eq 0 ]] || { printf 'fixture requires root\n' >&2; exit 2; }
[[ ! -e "$state_dir" ]] || { printf 'fixture state already exists\n' >&2; exit 2; }
IFS= read -r fixture_password
[[ ${#fixture_password} -ge 24 ]] || { printf 'fixture credential rejected\n' >&2; exit 2; }

install -d -m 0755 "$state_dir"
install -d -m 0700 "$state_dir/private" "$state_dir/state" \
  "$state_dir/cache" "$state_dir/lock" "$state_dir/log" "$state_dir/outside" "$state_dir/ncalrpc"
install -d -m 0555 "$state_dir/approved" "$state_dir/forbidden"
printf 'approved fixture document\n' >"$state_dir/approved/approved.txt"
printf 'outside sentinel\n' >"$state_dir/outside/outside-sentinel.txt"
chmod 0444 "$state_dir/approved/approved.txt" "$state_dir/outside/outside-sentinel.txt"
ln -s "$state_dir/outside/outside-sentinel.txt" "$state_dir/approved/escape-link"

useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$fixture_user"

cat >"$config_path" <<EOF
[global]
interfaces = lo
bind interfaces only = yes
smb ports = 445
server min protocol = SMB3_11
server max protocol = SMB3_11
host msdfs = no
map to guest = Never
disable netbios = yes
server role = standalone server
security = user
passdb backend = tdbsam:$state_dir/private/passdb.tdb
private dir = $state_dir/private
state directory = $state_dir/state
cache directory = $state_dir/cache
lock directory = $state_dir/lock
pid directory = $state_dir
ncalrpc dir = $state_dir/ncalrpc
log file = $state_dir/log/smbd.log

[aibox-demo-nas]
path = $state_dir/approved
read only = yes
browseable = no
smb encrypt = required
valid users = $fixture_user
follow symlinks = no
wide links = no

[forbidden]
path = $state_dir/forbidden
read only = yes
browseable = no
smb encrypt = required
invalid users = $fixture_user
EOF
chmod 0600 "$config_path"

printf '%s\n%s\n' "$fixture_password" "$fixture_password" | smbpasswd -s -c "$config_path" -a "$fixture_user" >/dev/null
unset fixture_password
testparm -s "$config_path" >/dev/null
smbd --foreground --no-process-group --configfile="$config_path" &
smbd_pid=$!
wait "$smbd_pid"
