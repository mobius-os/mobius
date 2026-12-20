#!/bin/sh
# Configure the externally-owned root capability before the entrypoint drops
# privileges. This file is baked root-owned; the live platform never sources it.

configure_agent_sudo() {
  _sudo_mode="${1:-1}"
  _sudo_dir="${2:-/etc/sudoers.d}"
  _visudo="${3:-/usr/sbin/visudo}"
  rm -f "$_sudo_dir/mobius-apt" "$_sudo_dir/mobius-agent"
  case "$_sudo_mode" in
    0)
      return 0
      ;;
    1)
      printf 'mobius ALL=(root) NOPASSWD: ALL\n' > "$_sudo_dir/mobius-agent" || return 1
      chmod 440 "$_sudo_dir/mobius-agent" || return 1
      "$_visudo" -cf "$_sudo_dir/mobius-agent" >/dev/null || {
        rm -f "$_sudo_dir/mobius-agent"
        return 1
      }
      return 0
      ;;
    *)
      echo "FATAL: MOBIUS_AGENT_SUDO must be 0 or 1." >&2
      return 64
      ;;
  esac
}

# True when the operator set the kill switch (same reading as above: unset is on).
agent_root_disabled() {
  [ "${MOBIUS_AGENT_SUDO:-1}" = "0" ]
}

# Where root may run or import code from. /data/platform belongs to the agent
# user, so with agent root disabled root must use the baked, root-owned copy
# instead. Usage: root_trusted_dir <served dir> <baked dir>
root_trusted_dir() {
  if agent_root_disabled; then
    printf '%s\n' "$2"
  else
    printf '%s\n' "$1"
  fi
}
