"""Read-only checks the dashboard offers as one-click buttons.

Each is a fixed shell command kept here, on the hub: the browser sends only the key.
"""
from __future__ import annotations

_GPU = r"""command -v nvidia-smi >/dev/null || { echo "no nvidia-smi on this machine"; exit 0; }
map=$(nvidia-smi --query-gpu=index,uuid --format=csv,noheader)
apps=$(nvidia-smi --query-compute-apps=gpu_uuid,pid,used_memory --format=csv,noheader,nounits)
[ -n "$apps" ] || { echo "no process is using a GPU"; exit 0; }
printf '%-4s %9s  %-8s %-12s %11s  %s\n' GPU MEMORY PID USER RUNNING COMMAND
echo "$apps" | while IFS=', ' read -r uuid pid mem; do
  idx=$(echo "$map" | grep -F "$uuid" | cut -d, -f1)
  who=$(ps -o user= -p "$pid" 2>/dev/null); age=$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ')
  what=$(ps -o args= -p "$pid" 2>/dev/null | cut -c1-120)
  printf '%-4s %5s MiB  %-8s %-12s %11s  %s\n' "$idx" "$mem" "$pid" "${who:-?}" "${age:-?}" "${what:-(not visible from here: inside a container?)}"
done | sort -n"""

CHECKS: dict[str, tuple[str, str]] = {
    "gpu": ("Who is on the GPUs", _GPU),
    "cpu": ("Top by CPU", "ps -eo pid,user,pcpu,pmem,etime,args --sort=-pcpu | head -n 16 | cut -c1-170"),
    "mem": ("Top by memory", "free -h; echo; ps -eo pid,user,pmem,rss,etime,args --sort=-rss | head -n 16 | cut -c1-170"),
    "disk": ("Disk", "df -h -x tmpfs -x devtmpfs -x overlay -x squashfs -x efivarfs 2>/dev/null; echo; "
                     "echo 'Largest in the home directory:'; du -xh --max-depth=1 ~ 2>/dev/null | sort -rh | head -n 12"),
    "docker": ("Containers", "command -v docker >/dev/null || { echo 'no docker on this machine'; exit 0; }; "
                             "docker ps --format 'table {{.Names}}\\t{{.Image}}\\t{{.Status}}' 2>&1 | head -n 40"),
    "load": ("Load and logins", "uptime; echo; who"),
}
