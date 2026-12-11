"""What is using this machine's memory - every program, not only ours.

The dashboard's memory meter often reads high, and the question that follows
is always "high because of what?". This answers it for the whole machine:
Edge, Teams, antivirus, Windows itself, and the launcher and its apps, side by
side, so a full meter can be traced to something rather than blamed on the
apps by default.

Strictly read-only, and deliberately so:

* It reads a process's name and how much memory it holds. Nothing else - not
  its command line, which is where people put passwords and tokens; not its
  owner; not its file path.
* It offers no way to end a process. A kill switch for anything on the
  machine, behind a shared password on plain HTTP, is precisely the accident
  the Server tab's password exists to stop.

The launcher runs without administrator rights, so Windows will not let it
read some system processes. Those are not quietly dropped: they are counted,
and the memory nobody could account for is shown as its own line, so the
table never claims to explain more than it can.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import psutil

# Other programs shown before the rest are folded into one line. The
# launcher's own rows are always shown, however small: those are the ones
# somebody opening this page is most likely to be asking about.
TOP_GROUPS = 15

# And never a row for something holding under this share of RAM - a list
# padded with 7 MB helpers at "0.0%" only hides the rows that matter.
MIN_SHARE = 0.005

# Plain-English names for the processes that tend to top this list on an
# office Windows machine. Only the cryptic ones - "chrome.exe" explains itself.
FRIENDLY = {
    "msedge.exe": "Microsoft Edge",
    "chrome.exe": "Google Chrome",
    "msmpeng.exe": "Microsoft Defender antivirus",
    "svchost.exe": "Windows background services",
    "memory compression": "Windows memory compression",
    "dwm.exe": "Windows desktop and window drawing",
    "explorer.exe": "Windows Explorer and the taskbar",
    "ms-teams.exe": "Microsoft Teams",
    "teams.exe": "Microsoft Teams",
    "outlook.exe": "Outlook",
    "onedrive.exe": "OneDrive",
    "searchindexer.exe": "Windows Search indexing",
    "code.exe": "Visual Studio Code",
    "node.exe": "Node.js",
    "python.exe": "Python (not part of the launcher)",
    "pythonw.exe": "Python (not part of the launcher)",
}

LAUNCHER = "launcher"
APP = "app"
OTHER = "other"


@dataclass
class Group:
    key: str
    label: str
    kind: str
    note: str = ""
    count: int = 0
    bytes: int = 0
    pids: list[int] = field(default_factory=list)


def _default_processes():
    # ad_value=None: a process Windows will not let us read comes back with
    # memory_info None instead of raising, so it can be counted rather than lost.
    for proc in psutil.process_iter(["pid", "name", "memory_info"], ad_value=None):
        yield proc.info


def snapshot(owners: dict[int, tuple[str, str]] | None = None,
             processes=None, memory=None, top: int = TOP_GROUPS) -> dict:
    """Every running process, grouped and ranked by the memory it holds.

    `owners` maps a pid to (kind, label) for the launcher's own processes and
    each app's, so they are named for what they are instead of disappearing
    into a "python.exe" row with every other Python program on the machine.

    Memory is the working set - what the process has in RAM right now, which
    is what a full meter is made of. Programs that share memory (forty Edge
    processes sharing one copy of Edge) are each counted in full, so a group
    of many can read somewhat higher than closing it would actually free.
    """
    owners = owners or {}
    memory = memory or psutil.virtual_memory()
    used = int(memory.total - memory.available)

    groups: dict[str, Group] = {}
    unreadable = 0

    for info in (processes if processes is not None else _default_processes()):
        pid = info.get("pid")
        mem = info.get("memory_info")
        if mem is None:
            unreadable += 1
            continue
        rss = int(getattr(mem, "rss", 0) or 0)
        if rss <= 0:
            continue    # the idle process, and anything holding nothing

        if pid in owners:
            kind, label = owners[pid]
            key = f"{kind}:{label}"
            note = "Dashboard, builds and screenshots" if kind == LAUNCHER else ""
        else:
            name = (info.get("name") or "").strip() or "(unnamed)"
            kind, label = OTHER, name
            key = f"{OTHER}:{name.lower()}"
            note = FRIENDLY.get(name.lower(), "")

        group = groups.get(key)
        if group is None:
            group = groups[key] = Group(key=key, label=label, kind=kind, note=note)
        group.count += 1
        group.bytes += rss
        group.pids.append(pid)

    ranked = sorted(groups.values(), key=lambda g: (-g.bytes, g.label.lower()))
    floor = memory.total * MIN_SHARE
    shown: list[Group] = []
    rest: list[Group] = []
    others_shown = 0
    for g in ranked:
        if g.kind in (LAUNCHER, APP):
            shown.append(g)
        elif others_shown < top and g.bytes >= floor:
            shown.append(g)
            others_shown += 1
        else:
            rest.append(g)
    accounted = sum(g.bytes for g in ranked)
    biggest = shown[0].bytes if shown else 1

    def row(g: Group) -> dict:
        return {
            "label": g.label,
            "kind": g.kind,
            "note": g.note,
            "count": g.count,
            "bytes": g.bytes,
            "percent_of_ram": round(g.bytes / memory.total * 100, 1) if memory.total else 0.0,
            # Bars are scaled to the biggest row, so the ranking reads at a
            # glance; the number beside each is the honest share of all RAM.
            "bar": round(g.bytes / biggest * 100, 1) if biggest else 0.0,
        }

    ours = [g for g in ranked if g.kind in (LAUNCHER, APP)]
    return {
        "taken_at": time.time(),
        "total": int(memory.total),
        "used": used,
        "available": int(memory.available),
        "percent": float(memory.percent),
        "rows": [row(g) for g in shown],
        "others": {"groups": len(rest), "count": sum(g.count for g in rest),
                   "bytes": sum(g.bytes for g in rest)},
        "ours_bytes": sum(g.bytes for g in ours),
        "unreadable": unreadable,
        # Memory Windows reports as in use that no process we could read
        # holds: system processes we may not inspect, drivers, the kernel's
        # own caches. Floored at zero, because shared memory counted once per
        # process can make the readable total come out higher than "used".
        "unaccounted": max(0, used - accounted),
    }
