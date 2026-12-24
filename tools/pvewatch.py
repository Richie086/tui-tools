#!/usr/bin/env python3
"""PVE // WATCH: live, read-only terminal view of a Proxmox VE cluster, for reboots and HA tests.

Standard library only; Python 3.11 or newer; Linux, macOS and Windows (Linux is the one it is tested on
most; see docs/platforms.md). Colour and animation switch themselves off when output isn't a terminal,
when NO_COLOR is set, or when PVEWATCH_NO_ANIM is set (animation only). Nothing here hides an error.

  python pvewatch.py --demo           fake data, no config, no SSH: try the screens
  python pvewatch.py --init           print an example config to start from
  python pvewatch.py                  menu (reads pvewatch.toml, see --init)
  python pvewatch.py --live           straight to the live view
  python pvewatch.py --once           one plain snapshot, no menu (two polls, so rates show)
  python pvewatch.py --no-cluster     no SSH: pings, ports and DNS only

Layer 1 (ping, SSH port, web port, DNS resolvers) needs no login and keeps working while a node is down.
Layer 2 (every guest, HA state, quorum, CPU, memory and network throughput) polls over SSH. Where OpenSSH
supports it (Linux, macOS) it opens one session per configured node at the start and reuses it; polling
uses BatchMode, so it never waits on a prompt. On a node it runs only two `pvesh get` calls and an `echo`
separator: it changes nothing. Your SSH account on the node must be allowed to run `pvesh get`.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import tomllib
from collections import deque
from concurrent.futures import ThreadPoolExecutor

WINDOWS = sys.platform == "win32"
if WINDOWS:
    import msvcrt
else:
    import select
    import termios
    import tty

# These defaults are the demo cluster: invented names and documentation addresses. A real run replaces them
# from a config file with configure().
NODES = {"pve1": "192.168.1.11", "pve2": "192.168.1.12", "pve3": "192.168.1.13"}
RESOLVERS = ["192.168.1.53", "192.168.1.54"]
DNS_NAME = "pve1.example.com"
MASTERS = ["pve1", "pve2"]
PORTS = {"ssh": 22, "web": 8006}
CLUSTER_NAME = "demo"
SSH_USER = ""
SSH_BY = "address"
USE_MASTERS = not WINDOWS  # OpenSSH on Windows has no ControlMaster, so there each poll is its own login


def _uid():
    return os.getuid() if hasattr(os, "getuid") else os.environ.get("USERNAME", "user")


SOCK_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", f"pvewatch-{_uid()}")
REMOTE = ("pvesh get /cluster/resources --output-format json; echo @@SPLIT@@; "
          "pvesh get /cluster/ha/status/current --output-format json")
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

CYAN, MAGENTA, YELLOW = (0, 240, 255), (255, 43, 214), (252, 238, 10)
GREEN, RED, DIM = (57, 255, 20), (255, 60, 90), (120, 120, 150)
_BASIC = {CYAN: "36", MAGENTA: "35", YELLOW: "33", GREEN: "32", RED: "31", DIM: "90"}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# ---------- configuration ----------
NAME_OK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
EXAMPLE_CONFIG = """# pvewatch.toml: which cluster to watch. Copy this file, then edit it.
# Only plain addresses and names go here: no passwords, tokens or keys.
name = "mycluster"                 # shown in the title bar

[nodes]                            # node name = address, in the order you want them listed (1 to 9)
pve1 = "192.168.1.11"
pve2 = "192.168.1.12"
pve3 = "192.168.1.13"

[ssh]
hosts = ["pve1", "pve2"]           # nodes to hold SSH sessions to; if one is rebooted the other keeps answering
user = "root"                      # optional: the account that may run `pvesh get` on a node
by = "address"                     # "address" connects to the node's address; "name" lets ~/.ssh/config resolve it

[dns]                              # optional: resolvers to check, and the name to ask them for
resolvers = ["192.168.1.53"]
name = "pve1.example.com"

[ports]                            # optional
ssh = 22
web = 8006
"""


SCOPE_OK = re.compile(r"[A-Za-z0-9_.-]{1,32}")


def host_ok(v) -> bool:
    """An IP address (an IPv6 one may carry a plain %scope) or a plain host name."""
    if not isinstance(v, str) or not v:
        return False
    addr, sep, scope = v.partition("%")
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return not sep and bool(NAME_OK.fullmatch(v)) and not v.endswith((".", "-"))
    return not sep or (ip.version == 6 and bool(SCOPE_OK.fullmatch(scope)))


def load_config(path: str) -> dict:
    """Read and check a config file. Raises ValueError with a message fit to show the user."""
    try:
        with open(path, "rb") as fh:
            cfg = tomllib.load(fh)
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path} is not valid TOML: {exc}") from exc
    nodes = cfg.get("nodes")
    if not isinstance(nodes, dict) or not 1 <= len(nodes) <= 9:
        raise ValueError("[nodes] must list 1 to 9 entries, like  pve1 = \"192.168.1.11\"")
    for n, addr in nodes.items():
        if not NAME_OK.fullmatch(n) or not host_ok(addr):
            raise ValueError(f"[nodes] {n!r}: needs a plain name (letters, digits, . _ -) and an IP address or host name")
    ssh = cfg.get("ssh", {})
    dns = cfg.get("dns", {})
    ports = cfg.get("ports", {})
    if not all(isinstance(x, dict) for x in (ssh, dns, ports)):
        raise ValueError("[ssh], [dns] and [ports] must be tables")
    hosts = ssh.get("hosts", list(nodes)[:2])
    if not isinstance(hosts, list) or not hosts or any(not isinstance(h, str) or h not in nodes for h in hosts):
        raise ValueError("[ssh] hosts must be a non-empty list of names from [nodes]")
    if ssh.get("by", "address") not in ("address", "name"):
        raise ValueError('[ssh] by must be "address" or "name"')
    user = ssh.get("user", "")
    if not isinstance(user, str) or (user and not NAME_OK.fullmatch(user)):
        raise ValueError("[ssh] user must be a plain account name")
    resolvers = dns.get("resolvers", [])
    if not isinstance(resolvers, list) or not all(host_ok(r) for r in resolvers):
        raise ValueError("[dns] resolvers must be a list of IP addresses or host names")
    if resolvers and not host_ok(dns.get("name")):
        raise ValueError("[dns] name is needed when resolvers are listed")
    for k in ("ssh", "web"):
        v = ports.get(k, PORTS[k])
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 65535:
            raise ValueError(f"[ports] {k} must be a port number")
    name = cfg.get("name", "cluster")
    if not isinstance(name, str) or len(name) > 40:
        raise ValueError("name must be a short string")
    return cfg


def configure(cfg: dict) -> None:
    """Apply a checked config to the module settings."""
    global DNS_NAME, SSH_USER, SSH_BY, CLUSTER_NAME
    NODES.clear()
    NODES.update(cfg["nodes"])
    MASTERS[:] = cfg.get("ssh", {}).get("hosts", list(NODES)[:2])
    RESOLVERS[:] = cfg.get("dns", {}).get("resolvers", [])
    DNS_NAME = cfg.get("dns", {}).get("name", "")
    PORTS.update({k: v for k, v in cfg.get("ports", {}).items() if k in PORTS})
    SSH_USER = cfg.get("ssh", {}).get("user", "")
    SSH_BY = cfg.get("ssh", {}).get("by", "address")
    CLUSTER_NAME = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", cfg.get("name", "cluster"))


def config_dir() -> str:
    if WINDOWS:
        return os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "pvewatch")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/pvewatch")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "pvewatch")


def find_config(explicit: str | None) -> str | None:
    """--config, then $PVEWATCH_CONFIG, then ./pvewatch.toml, then the per-user config directory."""
    if explicit:
        return explicit
    for cand in (os.environ.get("PVEWATCH_CONFIG"), "pvewatch.toml", os.path.join(config_dir(), "pvewatch.toml")):
        if cand and os.path.isfile(cand):
            return cand
    return None


def ssh_target(node: str) -> str:
    """What to hand to ssh for `node`: user@address, or the name when ~/.ssh/config should resolve it."""
    return (f"{SSH_USER}@" if SSH_USER else "") + (NODES.get(node, node) if SSH_BY == "address" else node)


def subtitle() -> str:
    return f"cluster {CLUSTER_NAME}  ·  reboot monitor"


# ---------- styling ----------
def color_on() -> bool:
    return sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


def anim_on() -> bool:
    return color_on() and "PVEWATCH_NO_ANIM" not in os.environ


def truecolor() -> bool:
    return os.environ.get("COLORTERM", "") in ("truecolor", "24bit")


def paint(text, rgb, bold=False) -> str:
    if not color_on():
        return str(text)
    code = "38;2;{};{};{}".format(*rgb) if truecolor() else _BASIC.get(rgb, "37")
    return f"\x1b[{'1;' if bold else ''}{code}m{text}\x1b[0m"


def shimmer(text: str, phase: float) -> str:
    """Cyan-to-magenta gradient whose colours slide along the text as phase grows."""
    if not color_on():
        return text
    n = max(len(text) - 1, 1)
    out = []
    for i, ch in enumerate(text):
        tri = abs(2 * ((i / n * 0.8 + phase) % 1.0) - 1)
        if truecolor():
            rgb = tuple(int(CYAN[k] + (MAGENTA[k] - CYAN[k]) * tri) for k in range(3))
            out.append(f"\x1b[1;38;2;{rgb[0]};{rgb[1]};{rgb[2]}m{ch}")
        else:
            out.append(f"\x1b[1;{'36' if tri < 0.5 else '35'}m{ch}")
    return "".join(out) + "\x1b[0m"


def vlen(s: str) -> int:
    return len(ANSI.sub("", s))


def pad(s: str, w: int) -> str:
    return s + " " * max(0, w - vlen(s))


def clip(s: str, w: int) -> str:
    out, n, i = [], 0, 0
    while i < len(s):
        m = ANSI.match(s, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        if n >= w:
            break
        out.append(s[i])
        n += 1
        i += 1
    return "".join(out) + ("\x1b[0m" if color_on() else "")


def mmss(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"


def dhm(sec: float) -> str:
    sec = int(sec)
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    return f"{d}d {h}h {m}m" if d else (f"{h}h {m}m" if h else f"{m}m {sec % 60}s")


def gib(b) -> str:
    return f"{(b or 0) / 2 ** 30:.1f} GiB"


def mbps(v) -> str:
    """Bytes per second as MB/s (1 MB = 10^6 bytes); `-` when there is no valid rate."""
    return "    -" if v is None else f"{v / 1e6:5.2f}"


def spark(vals, width: int = 24) -> str:
    """Last `width` samples as block characters, scaled to their own maximum."""
    vals = [v for v in list(vals)[-width:]]
    top = max((v for v in vals if v is not None), default=0)
    if top <= 0:
        return paint("▁" * len(vals), DIM)
    return paint("".join(" " if v is None else "▁▂▃▄▅▆▇█"[min(7, int(v / top * 7.999))] for v in vals), CYAN)


def bar(frac: float, width: int = 14) -> str:
    frac = max(0.0, min(1.0, frac or 0.0))
    filled = round(width * frac)
    rgb = GREEN if frac < 0.7 else (YELLOW if frac < 0.9 else RED)
    return paint("█" * filled, rgb) + paint("░" * (width - filled), DIM)


def width() -> int:
    return max(70, min(shutil.get_terminal_size((100, 30)).columns - 1, 118))


def box(title: str, body: list[str], w: int, rgb=CYAN) -> list[str]:
    """A rounded box with the title set into the top edge."""
    inner = w - 2
    t = f" {title} "
    top = paint("╭─", rgb) + paint(t, MAGENTA, True) + paint("─" * max(0, inner - 1 - vlen(t)) + "╮", rgb)
    side = paint("│", rgb)
    mid = [side + " " + pad(clip(ln, inner - 2), inner - 2) + " " + side for ln in body]
    return [top] + mid + [paint("╰" + "─" * inner + "╯", rgb)]


def banner_lines(phase: float, subtitle: str | None = None, compact=False) -> list[str]:
    subtitle = subtitle or globals()["subtitle"]()
    if compact:
        return [shimmer(f"▌ PVE // WATCH  ·  {subtitle}", phase)]
    title = "PVE // WATCH"
    inner = max(len(title), len(subtitle)) + 6
    rows = ["╔" + "═" * inner + "╗", "║" + title.center(inner) + "║",
            "║" + subtitle.center(inner) + "║", "╚" + "═" * inner + "╝"]
    return [shimmer(r, phase) for r in rows]


# ---------- probes (layer 1) and cluster (layer 2) ----------
def tcp_ms(ip, port):
    t0 = time.perf_counter()
    try:
        socket.create_connection((ip, port), timeout=1).close()
    except OSError:
        return None
    return (time.perf_counter() - t0) * 1000


def exe(name: str) -> str:
    """Path of a program to run. On Windows the current directory is searched first by default, so a
    downloaded folder holding ping.exe or ssh.exe would run it: look only in the PATH folders instead,
    and fail (FileNotFoundError, which every caller treats as 'not available') rather than fall back."""
    if not WINDOWS:
        return name
    here = os.path.normcase(os.path.abspath(os.getcwd()))
    keep = [d for d in os.environ.get("PATH", "").split(os.pathsep)
            if d and os.path.normcase(os.path.abspath(d)) != here]
    # Walk the folders ourselves: shutil.which() puts the current directory back in front on Windows.
    exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
    if sys.platform != "win32":
        exts = [""] + exts  # only so the tests can run this lookup on Linux and macOS
    for folder in keep:
        for ext in exts:
            cand = os.path.join(folder, name + ext)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    raise FileNotFoundError(name)


def ping_cmd(ip) -> list[str]:
    if WINDOWS:
        return [exe("ping"), "-n", "1", "-w", "1000", ip]
    if sys.platform == "darwin":
        return [exe("ping"), "-c", "1", "-W", "1000", ip]  # macOS counts the wait in milliseconds
    return [exe("ping"), "-c", "1", "-W", "1", ip]


def ping_ms(ip):
    try:
        p = subprocess.run(ping_cmd(ip), capture_output=True, text=True, check=False, timeout=5,
                           env={**os.environ, "LC_ALL": "C", "LANG": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"time[=<]\s*([\d.]+)", p.stdout)
    return float(m.group(1)) if p.returncode == 0 and m else None


def dns_query(name: str) -> bytes | None:
    """A minimal DNS query for the A record of `name`, or None if the name can't be encoded."""
    labels = name.rstrip(".").split(".")
    if not name or any(not 0 < len(x) <= 63 for x in labels) or len(name) > 253:
        return None
    try:
        q = b"".join(bytes([len(x)]) + x.encode("ascii") for x in labels) + b"\x00"
    except UnicodeEncodeError:
        return None
    return struct.pack(">HHHHHH", secrets.randbits(16), 0x0100, 1, 0, 0, 0) + q + struct.pack(">HH", 1, 1)


def dns_answers(query: bytes, reply: bytes) -> bool:
    """True when `reply` answers `query` with no error and at least one record."""
    if len(reply) < 12 or reply[:2] != query[:2]:
        return False
    flags, _qd, an = struct.unpack(">HHH", reply[2:8])
    return bool(flags & 0x8000) and flags & 0x000F == 0 and an > 0


def resolves(resolver) -> bool:
    """Does `resolver` answer for DNS_NAME? Pure Python, so it needs no dig or nslookup."""
    query = dns_query(DNS_NAME)
    if query is None:
        return False
    try:
        family, _, _, _, addr = socket.getaddrinfo(resolver, 53, type=socket.SOCK_DGRAM)[0]
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.settimeout(1.5)
            sock.connect(addr)  # only the resolver we asked may answer
            sock.send(query)
            return dns_answers(query, sock.recv(4096))
    except OSError:
        return False


def probe_net(pool):
    futs = {n: (pool.submit(ping_ms, ip), pool.submit(tcp_ms, ip, PORTS["ssh"]), pool.submit(tcp_ms, ip, PORTS["web"]))
            for n, ip in NODES.items()}
    res = {r: pool.submit(resolves, r) for r in RESOLVERS}
    lat = {n: tuple(f.result() for f in fs) for n, fs in futs.items()}
    return ({n: tuple(v is not None for v in vals) for n, vals in lat.items()},
            {r: f.result() for r, f in res.items()}, lat)


def socket_path(host) -> str:
    return f"{SOCK_DIR}/{host}"


def master_up(host) -> bool:
    if not USE_MASTERS:
        return False
    try:
        return subprocess.run([exe("ssh"), "-S", socket_path(host), "-O", "check", "--", ssh_target(host)],
                              capture_output=True, check=False, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_sock_dir() -> None:
    """Create the private directory for the SSH sessions, or refuse one that isn't ours alone."""
    if not USE_MASTERS:
        return
    try:
        os.mkdir(SOCK_DIR, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(SOCK_DIR)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != _uid() or st.st_mode & 0o077:
        sys.exit(f"refusing {SOCK_DIR}: it must be a real directory owned by you, with no group or other access")


def open_masters(hosts) -> list[str]:
    """Open an SSH session to each host that has none. Returns the hosts that still have none."""
    if not USE_MASTERS:
        return []
    ensure_sock_dir()
    failed = []
    for h in hosts:
        if master_up(h):
            continue
        print(f"Opening a session to {h} (passphrase and touch)...")
        try:
            subprocess.run([exe("ssh"), "-fN", "-o", "ControlMaster=yes", "-o", f"ControlPath={socket_path(h)}",
                            "-o", "ControlPersist=4h", "--", ssh_target(h)], check=False)
        except OSError as exc:
            print(f"cannot run ssh: {exc}", file=sys.stderr)
        if not master_up(h):
            failed.append(h)
            print(f"No session to {h}: the cluster view will use the other one, or be unavailable.",
                  file=sys.stderr)
    return failed


def close_masters(hosts) -> None:
    if not USE_MASTERS:
        return
    for h in hosts:
        try:
            subprocess.run([exe("ssh"), "-S", socket_path(h), "-O", "exit", "--", ssh_target(h)],
                           capture_output=True, check=False, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass


CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def scrub(obj):
    """Drop control characters (terminal escapes) from every string a node sent."""
    if isinstance(obj, str):
        return CONTROL.sub("", obj)
    if isinstance(obj, list):
        return [scrub(x) for x in obj]
    if isinstance(obj, dict):
        return {scrub(k) if isinstance(k, str) else k: scrub(v) for k, v in obj.items()}
    return obj


def num(v) -> float:
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    return float(v) if ok else 0.0


def text(v) -> str:
    return v if isinstance(v, str) else ""


def scalars(e: dict) -> dict:
    """An HA entry with every nested or odd value blanked, so the screens only see text and numbers."""
    return {k: (v if v is None or isinstance(v, (str, int, float, bool)) else "") for k, v in e.items()
            if isinstance(k, str)}


def counter(v):
    """A cumulative byte counter, or None when it is missing, negative or not a number."""
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0
    return float(v) if ok else None


def normalise(res, ha):
    """Keep only well-formed entries, so a surprise in the payload can't crash the screens."""
    if not isinstance(res, list) or not isinstance(ha, list):
        return None
    out = []
    for r in res:
        if not isinstance(r, dict):
            continue
        if r.get("type") == "node" and isinstance(r.get("node"), str):
            out.append({**r, "status": text(r.get("status")),
                        **{k: num(r.get(k)) for k in ("cpu", "mem", "maxmem", "uptime")}})
        elif (r.get("type") in ("qemu", "lxc") and isinstance(r.get("vmid"), int)
              and not isinstance(r.get("vmid"), bool) and isinstance(r.get("node"), str)):
            out.append({**r, "name": text(r.get("name")), "status": text(r.get("status")),
                        **{k: num(r.get(k)) for k in ("cpu", "mem", "maxmem")},
                        **{k: counter(r.get(k)) for k in ("netin", "netout")}})
    return out, [scalars(e) for e in ha if isinstance(e, dict)]


MAX_REPLY = 8 * 1024 * 1024  # a real answer is well under 1 MB; the read itself is not capped, only what we parse


def poll_cluster(hosts):
    """(answering host, resources, ha) from the first session that answers, else None."""
    for h in hosts:
        try:
            cmd = [exe("ssh")] + (["-S", socket_path(h), "-o", "ControlMaster=no"] if USE_MASTERS else []) + [
                "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "--", ssh_target(h), REMOTE]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=12, check=False)
            if p.returncode != 0 or "@@SPLIT@@" not in p.stdout or len(p.stdout) > MAX_REPLY:
                continue
            a, b = p.stdout.split("@@SPLIT@@")
            parts = normalise(scrub(json.loads(a)), scrub(json.loads(b)))
            if parts is not None:
                return h, parts[0], parts[1]
        except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
            continue
    return None


class RealSource:
    name = "ssh"

    def __init__(self, want_cluster=True):
        self.want_cluster = want_cluster

    def net(self, pool):
        return probe_net(pool)

    def cluster(self):
        return poll_cluster(MASTERS) if self.want_cluster else None

    def sessions(self):
        return {h: master_up(h) for h in MASTERS} if (self.want_cluster and USE_MASTERS) else {}


GUESTS = [(100, "web-01", "qemu", "pve3", False, 8), (101, "dns-01", "lxc", "pve2", False, 1),
          (102, "db-01", "lxc", "pve3", True, 1), (103, "cache-01", "lxc", "pve3", True, 1),
          (105, "dns-02", "lxc", "pve3", False, 1), (106, "mail-01", "lxc", "pve3", True, 1),
          (107, "desktop-01", "qemu", "pve3", False, 8), (108, "proxy-01", "lxc", "pve3", True, 1),
          (109, "build-01", "qemu", "pve2", False, 8), (110, "monitor-01", "lxc", "pve2", True, 2),
          (111, "files-01", "lxc", "pve3", True, 1), (112, "ci-01", "lxc", "pve2", True, 2),
          (113, "backup-01", "qemu", "pve2", False, 4)]


class DemoSource:
    """A looping 75-second pve3 reboot, to try the screens without a cluster."""
    name = "demo"

    def __init__(self):
        self.t0 = time.time()

    def _e(self) -> float:
        return (time.time() - self.t0) % 75

    def net(self, pool):
        e = self._e()
        up4 = not (16 <= e < 44)
        flags = {"pve1": (True, True, True), "pve2": (True, True, True),
                 "pve3": (up4, up4 or e >= 48, up4 or e >= 54)}
        if 44 <= e < 48:
            flags["pve3"] = (True, False, False)
        lat = {n: tuple(0.3 + 0.1 * i if ok else None for i, ok in enumerate(f)) for n, f in flags.items()}
        return flags, {r: True for r in RESOLVERS}, lat

    def cluster(self):
        e = self._e()
        offline = 18 <= e < 56
        res = []
        for n in NODES:
            up = (e - 56 if e >= 56 else 86400 * 3 + e) if n == "pve3" else 86400 * 3 + e
            res.append({"type": "node", "node": n, "status": "offline" if (n == "pve3" and offline) else "online",
                        "cpu": 0.04 + 0.01 * (e % 5), "mem": 6e9, "maxmem": 3.2e10 if n != "pve2" else 1.6e10,
                        "uptime": up})
        ha = [{"type": "quorum", "quorate": 1}, {"type": "master", "node": "pve1"}]
        for n in NODES:
            state = "maintenance mode" if (n == "pve3" and 8 <= e < 16) else "idle"
            ha.append({"type": "lrm", "node": n, "status": f"{n} ({state}, demo)"})
        for vmid, name, kind, home, is_ha, mem in GUESTS:
            node = "pve1" if (is_ha and home == "pve3" and e >= 12) else home
            status = "running"
            if home == "pve3" and not is_ha and 18 <= e < 62:
                status = "unknown"
            if is_ha and home == "pve3" and 8 <= e < 12:
                status = "stopped"
            g = {"type": kind, "vmid": vmid, "name": name, "node": node, "status": status,
                 "cpu": 0.01 * (vmid % 7), "mem": mem * 2 ** 30 * 0.4, "maxmem": mem * 2 ** 30}
            if status == "running":
                # Counters that grow like a real guest's: a steady rate with a slow wobble.
                el, rate = time.time() - self.t0, (vmid % 9 + 1) * 4e5
                g["netin"] = vmid * 1e6 + rate * (el + 0.6 * math.sin(el * 1.2))
                g["netout"] = vmid * 5e5 + rate * 0.4 * (el + 0.5 * math.sin(el * 0.9 + vmid))
            res.append(g)
            if is_ha:
                sid = ("ct:" if kind == "lxc" else "vm:") + str(vmid)
                ha.append({"type": "service", "sid": sid, "node": node,
                           "state": "migrate" if (home == "pve3" and 8 <= e < 12) else "started"})
        return "pve2", res, ha

    def sessions(self):
        return {h: True for h in MASTERS}


# ---------- cluster data helpers ----------
def ha_services(ha) -> dict:
    out = {}
    for e in ha:
        if e.get("type") == "service":
            sid = e.get("sid") or str(e.get("id", "")).replace("service:", "").split(" ")[-1]
            if sid:
                out[sid] = (e.get("state"), e.get("node"))
    return out


def sid_of(g) -> str:
    return ("ct:" if g["type"] == "lxc" else "vm:") + str(g["vmid"])


def split_resources(cluster):
    nodes, guests = {}, []
    if cluster:
        for r in cluster[1]:
            if r.get("type") == "node":
                nodes[r["node"]] = r
            elif r.get("type") in ("qemu", "lxc"):
                guests.append(r)
    return nodes, guests


# pvestatd refreshes the counters about every 10 s; a poll that sees the same value keeps the last rate
# for this long instead of showing a false 0 followed by a spike.
STALE_AFTER = 15.0


def compute_rates(prev: dict, guests: list, now: float):
    """(rates, next_prev). rates maps a guest's sid to (rx, tx) bytes per second.

    A guest has no rate (so it is left out) on its first sample, after its counters went backwards
    (restart), after it moved to another node (migration), or when `now` is not after the last sample.
    """
    rates, nxt = {}, {}
    for g in guests:
        rx, tx = g.get("netin"), g.get("netout")
        if rx is None or tx is None:
            continue
        sid, node = sid_of(g), g.get("node")
        old = prev.get(sid)
        if old is None or old["node"] != node or rx < old["rx"] or tx < old["tx"] or now <= old["at"]:
            nxt[sid] = {"at": now, "node": node, "rx": rx, "tx": tx, "rate": None}
            continue
        if rx == old["rx"] and tx == old["tx"] and now - old["at"] < STALE_AFTER:
            nxt[sid] = old  # same sample as last time: keep it, and its rate, until it moves or goes stale
            if old["rate"]:
                rates[sid] = old["rate"]
            continue
        rate = ((rx - old["rx"]) / (now - old["at"]), (tx - old["tx"]) / (now - old["at"]))
        nxt[sid] = {"at": now, "node": node, "rx": rx, "tx": tx, "rate": rate}
        rates[sid] = rate
    return rates, nxt


def sum_rates(rates: dict, guests: list, node=None):
    """(rx, tx) summed over the guests (on `node` if given) that have a rate.

    No guests there at all is a real 0; guests but no rate for any of them is None (unknown).
    """
    mine = [g for g in guests if node is None or g.get("node") == node]
    got = [rates[sid_of(g)] for g in mine if sid_of(g) in rates]
    if mine and not got:
        return None
    return sum(r[0] for r in got), sum(r[1] for r in got)


def lrm_text(cluster, node) -> str:
    if cluster:
        for e in cluster[2]:
            if e.get("type") == "lrm" and e.get("node") == node:
                return str(e.get("status", ""))
    return ""


def phase(flags, cstatus, lrm) -> tuple[str, str, tuple]:
    """Best guess at where a node is in a reboot, from the checks that pass."""
    p, s, w = flags
    if not p:
        return "DOWN", "no ping: powered off or rebooting", RED
    if not s:
        return "BOOTING", "network is up, SSH not answering yet", YELLOW
    if not w:
        return "BOOTING", "SSH is up, the Proxmox web service is not answering yet", YELLOW
    if cstatus not in ("online", "-"):
        return "JOINING", "web is up, the cluster still shows it offline", YELLOW
    if "maintenance" in lrm.lower():
        return "MAINTENANCE", "up; HA has drained it or is draining it", CYAN
    if cstatus == "-":
        return "UP", "network checks pass (no cluster view)", GREEN
    return "UP", "all checks pass and the cluster sees it online", GREEN


def snapshot_keys(nodes, resolvers, cluster, want_cluster) -> dict:
    keys = {}
    cl_nodes, _ = split_resources(cluster)
    for n, flags in nodes.items():
        p, s, w = flags
        keys[f"node {n}"] = f"ping={'up' if p else 'DOWN'} ssh={'up' if s else 'DOWN'} web={'up' if w else 'DOWN'}"
        keys[f"phase {n}"] = phase(flags, cl_nodes.get(n, {}).get("status", "-"), lrm_text(cluster, n))[0]
    for r, ok in resolvers.items():
        keys[f"dns {r}"] = "answers" if ok else "NOT ANSWERING"
    if want_cluster:
        keys["cluster view"] = f"via {cluster[0]}" if cluster else "UNAVAILABLE"
    if cluster:
        _, guests = split_resources(cluster)
        svc = ha_services(cluster[2])
        for n, r in cl_nodes.items():
            keys[f"cluster node {n}"] = r.get("status", "?")
        for g in guests:
            sid = sid_of(g)
            keys[f"{sid} {g.get('name', '')}"] = f"{g.get('status')} on {g.get('node')}" + (
                f", ha {svc[sid][0]}" if sid in svc else "")
        for e in cluster[2]:
            if e.get("type") == "quorum":
                keys["quorum"] = "yes" if e.get("quorate") else "NO"
    return keys


def level(text: str) -> str:
    if re.search(r"\b(DOWN|NOT ANSWERING|offline|stopped|unknown|NO|UNAVAILABLE|error|fence)\b", text):
        return "bad"
    if re.search(r"\b(up|online|running|answers|started|yes)\b", text, re.IGNORECASE):
        return "good"
    return "warn"


# ---------- background poller ----------
class Poller(threading.Thread):
    def __init__(self, source, interval, want_cluster):
        super().__init__(daemon=True)
        self.source, self.interval, self.want_cluster = source, interval, want_cluster
        self.lock = threading.Lock()
        self.wake, self.halt = threading.Event(), threading.Event()
        self.snap = None
        self.busy = self.paused = self.force = False
        self.next_at = time.time()
        self.events: deque = deque(maxlen=120)
        self.changed: dict = {}
        self.down_since: dict = {}
        self.back_after: dict = {}
        self.phase_since: dict = {}
        self.stats = {"polls": 0, "errors": 0, "last_error": "", "last_ms": 0.0}
        self._prev: dict = {}
        self._net_prev: dict = {}
        self.history: dict = {}

    def run(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            while not self.halt.is_set():
                if not self.paused or self.force:
                    self.force = False
                    self._poll(pool)
                self.next_at = time.time() + self.interval
                self.wake.wait(self.interval)
                self.wake.clear()

    def _poll(self, pool):
        self.busy = True
        t0 = time.time()
        try:
            flags, resolvers, lat = self.source.net(pool)
            cluster = self.source.cluster()
            sessions = self.source.sessions()
            keys = snapshot_keys(flags, resolvers, cluster, self.want_cluster)
        except Exception as exc:  # noqa: BLE001 - a dying poll thread would freeze the screen; the error is shown instead
            with self.lock:
                self.stats["errors"] += 1
                self.stats["last_error"] = f"{type(exc).__name__}: {exc}"
                self.events.append((time.time(), "bad", f"poll error: {exc}"))
            self.busy = False
            return
        now = time.time()
        with self.lock:
            for n, (p, _s, w) in flags.items():
                if not (p and w) and n not in self.down_since:
                    self.down_since[n] = now
                elif p and w and n in self.down_since:
                    self.back_after[n] = (now, now - self.down_since.pop(n))
            for k, v in keys.items():
                if k.startswith("phase ") and self.phase_since.get(k, (None,))[0] != v:
                    self.phase_since[k] = (v, now)
                if self._prev and self._prev.get(k) != v:
                    self.events.append((now, level(v), f"{k}: {self._prev.get(k, '-')} → {v}"))
                    self.changed[k] = now
            self._prev = keys
            guests = split_resources(cluster)[1]
            rates, self._net_prev = compute_rates(self._net_prev, guests, now)
            for k, tot in [("cluster", sum_rates(rates, guests))] + [(n, sum_rates(rates, guests, n)) for n in flags]:
                self.history.setdefault(k, deque(maxlen=60)).append(tot and tot[0] + tot[1])
            self.stats["polls"] += 1
            self.stats["last_ms"] = (now - t0) * 1000
            self.snap = {"flags": flags, "resolvers": resolvers, "lat": lat, "cluster": cluster,
                         "sessions": sessions, "at": now, "rates": rates}
        self.busy = False

    def poke(self):
        self.force = True
        self.wake.set()

    def stop(self):
        self.halt.set()
        self.wake.set()

    def view(self):
        with self.lock:
            return (self.snap, list(self.events), dict(self.changed), dict(self.down_since),
                    dict(self.back_after), dict(self.phase_since), dict(self.stats))

    def hist(self, key):
        with self.lock:
            return list(self.history.get(key, ()))


# ---------- screens ----------
def tag(label: str, ok: bool) -> str:
    return paint(f"{label}✔", GREEN, True) if ok else paint(f"{label}✖", RED, True)


def state_cell(status: str) -> str:
    if status == "running":
        return paint("● running", GREEN)
    if status == "stopped":
        return paint("○ stopped", RED, True)
    return paint(f"? {status}", YELLOW, True)


def title_block(t: float, subtitle: str, rows: int, plain: bool) -> list[str]:
    if plain:
        return [f"PVE // WATCH  {subtitle}"]
    ph = (t * 0.25) % 1.0 if anim_on() else 0.0
    return banner_lines(ph, subtitle, compact=rows < 34)


def net_cell(rate) -> str:
    """`↓ rx ↑ tx` in MB/s for one (rx, tx) pair, or dashes when there is no rate yet."""
    rx, tx = rate if rate else (None, None)
    return f"{paint('↓', GREEN, True)}{mbps(rx)} {paint('↑', MAGENTA, True)}{mbps(tx)}"


def throughput_box(p: Poller, snap, guests, w: int) -> list[str]:
    """Live TX/RX per host and for the cluster, summed from the guests, with a short history."""
    rates = snap.get("rates", {})
    rows = []
    for key in list(snap["flags"]) + ["cluster"]:
        tot = sum_rates(rates, guests, None if key == "cluster" else key)
        label = paint("cluster total", YELLOW, True) if key == "cluster" else paint(key, CYAN, True)
        rows.append(f" {pad(label, 13)} {net_cell(tot)} MB/s   {spark(p.hist(key))}")
    if not rates:
        rows.append(paint("  no rate yet: needs two polls with the cluster view (receive = into the guest, transmit = out of it)", DIM))
    return box("THROUGHPUT  MB/s  ↓ receive  ↑ transmit", rows, w)


def live_lines(p: Poller, t: float, rows: int, problems_only: bool, w: int, plain=False) -> list[str]:
    snap, events, changed, down_since, back_after, _ps, _st = p.view()
    anim = anim_on() and not plain
    blink = int(t * 2) % 2 == 0
    phase_t = (t * 0.25) % 1.0 if anim else 0.0
    lines = title_block(t, subtitle(), rows, plain)
    spin = SPIN[int(t * 10) % len(SPIN)] if anim else "…"
    if snap is None:
        return lines + box("STATUS", [paint(f"{spin} waiting for the first poll", DIM)], w)

    cluster = snap["cluster"]
    cl_nodes, guests = split_resources(cluster)
    svc = ha_services(cluster[2]) if cluster else {}
    s_spin = SPIN[int(t * 10) % len(SPIN)] if (anim and p.busy) else ("●" if anim else "-")
    age = time.time() - snap["at"]
    age_rgb = GREEN if age < 12 else (YELLOW if age < 30 else RED)
    left = max(0.0, p.next_at - time.time())
    frac = 1 - min(1.0, left / p.interval) if p.interval else 1
    nbar = paint("█" * round(10 * frac), CYAN) + paint("░" * (10 - round(10 * frac)), DIM)
    state = paint("PAUSED" if p.paused else "polling", YELLOW if p.paused else CYAN)
    ago = paint(mmss(age) if age >= 60 else f"{int(age)}s", age_rgb)
    l1 = f"{paint(s_spin, CYAN, True)} {state}   last {ago} ago   next {nbar}"
    if cluster:
        quorum = next((bool(e.get("quorate")) for e in cluster[2] if e.get("type") == "quorum"), None)
        master = next((e.get("node") for e in cluster[2] if e.get("type") == "master"), None)
        l2 = ("quorum " + (paint("● yes", GREEN, True) if quorum else paint("● NO", RED, True))
              + f"   HA master {paint(master or '-', CYAN)}   {paint('cluster view via ' + cluster[0], DIM)}")
    elif p.want_cluster:
        l2 = paint("cluster view unavailable: layer 1 below still works", RED, True)
    else:
        l2 = paint("layer 1 only (--no-cluster)", DIM)
    lines += box("STATUS", [l1, l2], w)

    body = []
    for n, (pg, ss, ww) in snap["flags"].items():
        if pg and ss and ww:
            dot = paint("●", GREEN, True)
        elif not pg:
            dot = paint("●" if (blink or not anim) else "○", RED, True)
        else:
            dot = paint("◐", YELLOW, True)
        c = cl_nodes.get(n, {}).get("status", "-")
        crgb = GREEN if c == "online" else (RED if c != "-" else DIM)
        extra = ""
        if n in down_since:
            extra = paint(f"DOWN {mmss(time.time() - down_since[n])}", RED, True)
        elif n in back_after and time.time() - back_after[n][0] < 180:
            extra = paint(f"back after {mmss(back_after[n][1])}", GREEN, True)
        mark = paint("▌", MAGENTA, True) if time.time() - changed.get(f"node {n}", 0) < 4 else " "
        body.append(f"{mark}{dot} {paint(str(list(NODES).index(n) + 1), DIM)} {pad(paint(n, CYAN, True), 7)} "
                    f"{NODES[n]:<14} {tag('ping', pg)} {tag('ssh', ss)} {tag('web', ww)}  "
                    f"{pad(paint(c, crgb), 9)} {extra}")
    if snap["resolvers"]:
        body.append(paint("  DNS ", DIM) + "   ".join(
            f"{r} " + (paint('●', GREEN, True) if ok else paint('● NOT ANSWERING', RED, True))
            for r, ok in snap["resolvers"].items()))
    lines += box("NODES", body, w)
    if cluster:
        lines += throughput_box(p, snap, guests, w)

    if guests:
        body, shown = [], 0
        for g in sorted(guests, key=lambda g: (g.get("node", ""), g["vmid"])):
            st, sid = g.get("status", "?"), sid_of(g)
            if problems_only and st == "running" and (sid not in svc or svc[sid][0] == "started"):
                continue
            shown += 1
            flash = time.time() - changed.get(f"{sid} {g.get('name', '')}", 0) < 4
            mark = paint("▌", MAGENTA if (blink or not anim) else CYAN, True) if flash else " "
            ha = ""
            if sid in svc:
                hs, hn = svc[sid]
                ha = paint(f"ha {hs}", GREEN if hs == "started" else YELLOW, True) + (
                    "" if hn == g.get("node") else paint(f" → {hn}", YELLOW))
            body.append(f"{mark}{g['vmid']:<4} {pad(paint(g.get('name', ''), CYAN, flash), 13)} "
                        f"{g['type']:<5} {g.get('node', ''):<7} {pad(state_cell(st), 12)} "
                        f"{net_cell(snap.get('rates', {}).get(sid))} {ha}")
        if not body:
            body = [paint("everything is running", GREEN)]
        lines += box(f"GUESTS  {shown}/{len(guests)}   MB/s ↓ receive ↑ transmit", body, w)

    room = max(3, rows - len(lines) - 5)
    body = [paint("nothing has changed since this started", DIM)] if not events else []
    for ts, lv, text in events[-room:]:
        rgb = {"good": GREEN, "bad": RED}.get(lv, YELLOW)
        fresh = time.time() - ts < 2.5
        txt = shimmer(text, phase_t) if (fresh and anim) else paint(text, rgb, fresh)
        body.append(f"{paint(time.strftime('%H:%M:%S', time.localtime(ts)), DIM)}  {txt}")
    lines += box("EVENTS", body, w)
    if not plain:
        lines.append(paint(f"  q menu   1-{len(NODES)} host focus   space pause   r refresh   d problems only"
                           + ("  [on]" if problems_only else ""), DIM))
    return lines


def host_lines(p: Poller, node: str, t: float, rows: int, w: int, debug: bool) -> list[str]:
    snap, events, _changed, _down, _back, phase_since, stats = p.view()
    idx = list(NODES).index(node) + 1
    lines = title_block(t, f"host focus · {node}", rows, False)
    if snap is None:
        return lines + box("STATUS", [paint("waiting for the first poll", DIM)], w)
    anim = anim_on()
    blink = int(t * 2) % 2 == 0
    flags = snap["flags"][node]
    cluster = snap["cluster"]
    cl_nodes, guests = split_resources(cluster)
    cn = cl_nodes.get(node, {})
    cstatus = cn.get("status", "-")
    lrm = lrm_text(cluster, node)
    label, why, rgb = phase(flags, cstatus, lrm)
    since = phase_since.get(f"phase {node}", (label, time.time()))[1]
    dot = "●" if (blink or not anim or label != "DOWN") else "○"
    lines += box(f"{node} · PHASE", [
        f"{paint(dot, rgb, True)} {paint(label, rgb, True)}  {paint('for ' + mmss(time.time() - since), DIM)}",
        why,
        paint("DOWN → BOOTING → JOINING → UP", DIM) + "   " + paint("(a guess from the checks that pass)", DIM)], w)

    lat = snap["lat"][node]

    def ms(v):
        return paint(f"{v:5.1f} ms", GREEN) if v is not None else paint("  no reply", RED, True)

    link = [f"ping {ms(lat[0])}   ssh :{PORTS['ssh']} {ms(lat[1])}   web :{PORTS['web']} {ms(lat[2])}   {NODES[node]}"]
    if cn:
        link.append(f"cluster {paint(cstatus, GREEN if cstatus == 'online' else RED, True)}   "
                    f"uptime {paint(dhm(cn.get('uptime', 0)), CYAN)}" + (
                        paint("   ← just rebooted", YELLOW, True) if cn.get("uptime", 1e9) < 300 else ""))
        link.append(f"cpu {bar(cn.get('cpu', 0))} {cn.get('cpu', 0) * 100:4.1f}%    "
                    f"mem {bar(cn.get('mem', 0) / (cn.get('maxmem') or 1))} "
                    f"{gib(cn.get('mem'))} / {gib(cn.get('maxmem'))}")
    else:
        link.append(paint("no cluster data for this node (open the SSH sessions for CPU, memory and uptime)", DIM))
    if cn:
        tot = sum_rates(snap.get("rates", {}), guests, node)
        link.append(f"net {net_cell(tot)} MB/s (sum of its guests)   {spark(p.hist(node))}")
    lines += box("LINK & RESOURCES", link, w)

    ha_here = [g for g in guests if g.get("node") == node and sid_of(g) in ha_services(cluster[2])] if cluster else []
    master = next((e.get("node") for e in cluster[2] if e.get("type") == "master"), None) if cluster else None
    maint = "maintenance" in lrm.lower()
    lines += box("HA", [
        f"LRM  {paint(lrm or 'no data', CYAN if lrm else DIM)}",
        (f"HA master here: {paint('yes' if master == node else 'no', CYAN)}   "
         f"HA guests here: {paint(str(len(ha_here)), CYAN)}   "
         f"maintenance mode: {paint('YES' if maint else 'no', YELLOW if maint else DIM, maint)}")], w)

    mine = sorted((g for g in guests if g.get("node") == node), key=lambda g: g["vmid"])
    svc = ha_services(cluster[2]) if cluster else {}
    body = []
    for g in mine:
        sid = sid_of(g)
        ha = paint(f"ha {svc[sid][0]}", GREEN if svc[sid][0] == "started" else YELLOW, True) if sid in svc else paint("no HA", DIM)
        body.append(f"{g['vmid']:<4} {pad(paint(g.get('name', ''), CYAN), 13)} {g['type']:<5} "
                    f"{pad(state_cell(g.get('status', '?')), 12)} cpu {g.get('cpu', 0) * 100:4.1f}% "
                    f"mem {gib(g.get('mem'))}/{gib(g.get('maxmem'))} "
                    f"{net_cell(snap.get('rates', {}).get(sid))} {ha}")
    lines += box(f"GUESTS ON {node}  {len(mine)}", body or [paint("none (or no cluster data)", DIM)], w)

    names = {node} | {g.get("name") for g in mine} | {sid_of(g) for g in mine}
    mine_ev = [e for e in events if any(n and n in e[2] for n in names)]
    dbg_rows = 9 if debug else 0
    room = max(3, rows - len(lines) - dbg_rows - 5)
    body = []
    for ts, lv, text in mine_ev[-room:]:
        c = {"good": GREEN, "bad": RED}.get(lv, YELLOW)
        body.append(f"{paint(time.strftime('%H:%M:%S', time.localtime(ts)), DIM)}  {paint(text, c)}")
    lines += box("TIMELINE", body or [paint("nothing has changed for this host yet", DIM)], w)

    if debug:
        sess = "   ".join(f"{h} " + (paint("open", GREEN) if ok else paint("CLOSED", RED, True))
                          for h, ok in snap["sessions"].items()) or paint("none (not using SSH)", DIM)
        err = stats["last_error"]
        lines += box("DEBUG · how this screen gets its data", [
            (f"source {paint(p.source.name, CYAN)}   interval {p.interval:g}s   polls {stats['polls']}   "
             f"last poll {stats['last_ms']:.0f} ms   errors {paint(str(stats['errors']), RED if stats['errors'] else DIM)}"),
            f"cluster view  {paint('via ' + cluster[0], CYAN) if cluster else paint('none', RED, True)}   sessions  {sess}",
            f"last error  {paint(err, RED) if err else paint('none', DIM)}",
            paint(f"probes  ping x1 · tcp connect :{PORTS['ssh']} :{PORTS['web']} (1s) · DNS query to each resolver (1.5s)", DIM),
            paint("cluster " + REMOTE.split(";")[0] + " (+ /cluster/ha/status/current)", DIM),
            paint("read-only: two `pvesh get` calls and an echo marker, nothing else", DIM)], w)
    lines.append(paint(f"  ←/→ or 1-{len(NODES)} host ({idx}/{len(NODES)})   b debug {'on' if debug else 'off'}   space pause   r refresh   q back", DIM))
    return lines


def readiness(node: str, snap) -> tuple[str, list[tuple[str, str]], list[str]]:
    """Read-only advice on whether `node` can be rebooted now."""
    items: list[tuple[str, str]] = []
    cluster = snap["cluster"]
    if not cluster:
        return "UNKNOWN", [("bad", "no cluster view: open the SSH sessions first")], []
    _, res, ha = cluster
    quorate = any(e.get("type") == "quorum" and e.get("quorate") for e in ha)
    items.append(("good" if quorate else "bad", "cluster has quorum" if quorate else "cluster has NO quorum"))
    blocked = not quorate
    others = [n for n in NODES if n != node]
    online = {r["node"]: r.get("status") for r in res if r.get("type") == "node"}
    if not all(snap["flags"][node]):
        items.append(("bad", f"{node} itself is not fully up"))
        blocked = True
    for n in others:
        ok = online.get(n) == "online" and all(snap["flags"][n])
        items.append(("good" if ok else "bad", f"{n} is online" if ok else f"{n} is NOT fully up"))
        blocked = blocked or not ok
    down = [r for r, ok in snap["resolvers"].items() if not ok]
    if snap["resolvers"]:
        items.append(("bad" if down else "good",
                      f"DNS resolver {', '.join(down)} not answering" if down else "all DNS resolvers answer"))
    blocked = blocked or bool(down)
    svc = ha_services(ha)
    _, guests = split_resources(cluster)
    mine = [g for g in guests if g.get("node") == node]
    ha_here = [g for g in mine if sid_of(g) in svc]
    plain = [g for g in mine if sid_of(g) not in svc and g.get("status") == "running"]
    maint = "maintenance" in lrm_text(cluster, node).lower()
    if ha_here:
        items.append(("good" if maint else "warn",
                      f"{len(ha_here)} HA guest(s) here: " + ", ".join(g["name"] for g in ha_here)
                      + (" (node is in maintenance mode)" if maint else " (drain first)")))
    if plain:
        items.append(("warn", f"{len(plain)} guest(s) will go down with the reboot: "
                              + ", ".join(g["name"] for g in plain)))
    other = others[0] if others else node
    cmds = []
    if ha_here and not maint:
        cmds.append(f"ssh {shlex.quote(ssh_target(other))} 'ha-manager crm-command node-maintenance enable {node}'")
    later = f"# afterwards: ssh {shlex.quote(ssh_target(other))} 'ha-manager crm-command node-maintenance disable {node}'"
    cmds += [f"ssh {shlex.quote(ssh_target(node))} reboot", later]
    verdict = "NOT READY" if blocked else ("DRAIN FIRST" if ha_here and not maint else "READY")
    return verdict, items, cmds


def readiness_lines(node, snap, t, rows, w) -> list[str]:
    verdict, items, cmds = readiness(node, snap)
    rgb = {"READY": GREEN, "DRAIN FIRST": YELLOW}.get(verdict, RED)
    lines = title_block(t, f"reboot readiness · {node}", rows, False)
    checks = []
    for lv, text in items:
        icon = {"good": paint("✔", GREEN, True), "bad": paint("✖", RED, True)}.get(lv, paint("⚠", YELLOW, True))
        checks.append(f"{icon} {text}")
    lines += box(f"CAN {node} BE REBOOTED NOW?", checks + ["", paint(f" {verdict} ", rgb, True)], w, rgb)
    lines += box("COMMANDS (not run)", [paint(c, DIM if c.startswith("#") else CYAN) for c in cmds], w)
    lines.append(paint("  any key: back", DIM))
    return lines


# ---------- terminal ----------
KEYMAP = {b"\x1b[A": "up", b"\x1b[B": "down", b"\x1b[C": "right", b"\x1b[D": "left",
          b"\r": "enter", b"\n": "enter", b"\x1b": "esc"}


WIN_KEYS = {"H": "up", "P": "down", "K": "left", "M": "right"}


def enable_ansi() -> None:
    """Windows 10+ consoles only interpret colour and cursor codes once asked to."""
    if not WINDOWS:
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        for std in (-11, -12):  # stdout, stderr
            h = k32.GetStdHandle(std)
            mode = ctypes.c_uint32()
            if k32.GetConsoleMode(h, ctypes.byref(mode)):
                k32.SetConsoleMode(h, mode.value | 0x0004)
    except (OSError, AttributeError):
        pass


class Term:
    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.old = None

    def raw(self):
        if not WINDOWS:
            self.old = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        sys.stdout.flush()

    def cooked(self):
        if self.old is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
            self.old = None
        sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()

    def key(self, timeout: float):
        if WINDOWS:
            end = time.time() + timeout
            while not msvcrt.kbhit():
                if time.time() >= end:
                    return None
                time.sleep(0.02)
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                return WIN_KEYS.get(msvcrt.getwch())
            return {"\r": "enter", "\x1b": "esc"}.get(ch, ch)
        if not select.select([self.fd], [], [], timeout)[0]:
            return None
        data = os.read(self.fd, 16)
        return KEYMAP.get(data, data.decode(errors="ignore")[:1])


def draw(lines: list[str]) -> None:
    cols, rows = shutil.get_terminal_size((100, 30))
    buf = ["\x1b[H"]
    for ln in lines[:rows - 1]:
        buf.append(clip(ln, cols - 1) + "\x1b[K\n")
    buf.append("\x1b[J")
    sys.stdout.write("".join(buf))
    sys.stdout.flush()


def intro() -> None:
    if not anim_on():
        return
    full = banner_lines(0.0)
    for i in range(1, len(full) + 1):
        draw(full[:i])
        time.sleep(0.07)
    draw(full + ["", paint("  ░▒▓█ neon mode on █▓▒░", DIM)])
    time.sleep(0.25)


def frame_rows() -> int:
    return shutil.get_terminal_size((100, 30)).lines


def choose(term: Term, title: str, items: list[str], poller: Poller):
    sel, t0 = 0, time.time()
    while True:
        t = time.time() - t0
        body = []
        for i, it in enumerate(items):
            body.append(paint(f"▌ ▸ {i + 1}. ", MAGENTA, True) + paint(it, CYAN, True) if i == sel
                        else paint(f"    {i + 1}. {it}", DIM))
        snap = poller.view()[0]
        status = "waiting for first poll" if snap is None else (
            "cluster view via " + snap["cluster"][0] if snap["cluster"] else "layer 1 only (no cluster view)")
        lines = title_block(t, subtitle(), frame_rows(), False)
        lines += box(title, body, width()) + [paint(f"  {status}", DIM),
                                              paint("  ↑↓ move   enter select   1-9 jump   q back", DIM)]
        draw(lines)
        k = term.key(0.12)
        if k in ("up", "k"):
            sel = (sel - 1) % len(items)
        elif k in ("down", "j"):
            sel = (sel + 1) % len(items)
        elif k == "enter":
            return sel
        elif k and k.isdigit() and 1 <= int(k) <= len(items):
            return int(k) - 1
        elif k in ("q", "esc"):
            return None


def common_keys(k, p: Poller) -> None:
    if k == " ":
        p.paused = not p.paused
    elif k == "r":
        p.poke()


def live(term: Term, p: Poller) -> None:
    t0, problems = time.time(), False
    while True:
        draw(live_lines(p, time.time() - t0, frame_rows(), problems, width()))
        k = term.key(0.1 if anim_on() else 0.5)
        if k in ("q", "esc"):
            return
        common_keys(k, p)
        if k == "d":
            problems = not problems
        elif k and k.isdigit() and 1 <= int(k) <= len(NODES):
            host_focus(term, p, int(k) - 1)


def host_focus(term: Term, p: Poller, idx: int) -> None:
    names, t0, debug = list(NODES), time.time(), True
    while True:
        draw(host_lines(p, names[idx], time.time() - t0, frame_rows(), width(), debug))
        k = term.key(0.1 if anim_on() else 0.5)
        if k in ("q", "esc"):
            return
        common_keys(k, p)
        if k == "b":
            debug = not debug
        elif k in ("right", "l"):
            idx = (idx + 1) % len(names)
        elif k in ("left", "h"):
            idx = (idx - 1) % len(names)
        elif k in ("1", "2", "3"):
            idx = int(k) - 1


def wait_key(term: Term, render) -> None:
    t0 = time.time()
    while True:
        draw(render(time.time() - t0))
        if term.key(0.12):
            return


def menu(term: Term, p: Poller, args) -> None:
    items = ["Live watch", "Host focus", "Reboot readiness check", "Snapshot to scrollback",
             "SSH sessions", "Quit"]
    while True:
        pick = choose(term, "MAIN MENU", items, p)
        if pick in (None, 5):
            return
        if pick == 0:
            live(term, p)
        elif pick == 1:
            node = choose(term, "WHICH HOST?", list(NODES), p)
            if node is not None:
                host_focus(term, p, node)
        elif pick == 2:
            snap = p.view()[0]
            if snap is None:
                wait_key(term, lambda t: title_block(t, "reboot readiness", frame_rows(), False)
                         + box("NO DATA", [paint("try again in a few seconds", YELLOW)], width()))
                continue
            node = choose(term, "WHICH NODE ARE YOU ABOUT TO REBOOT?", list(NODES), p)
            if node is not None:
                name = list(NODES)[node]
                wait_key(term, lambda t, name=name, snap=snap: readiness_lines(name, p.view()[0] or snap, t,
                                                                                   frame_rows(), width()))
        elif pick == 3:
            term.cooked()
            print("\n".join(live_lines(p, 0.0, 200, False, 100, plain=True)))
            input("\nEnter to return to the menu ")
            term.raw()
        elif pick == 4:
            term.cooked()
            if not USE_MASTERS:
                print("This platform keeps no SSH sessions open: each poll logs in on its own (BatchMode).")
            for h in MASTERS if USE_MASTERS else []:
                print(f"{h}: " + ("session open" if master_up(h) else "no session"))
            if (USE_MASTERS and not args.demo and not args.no_cluster
                    and input("Open missing sessions? [y/N] ").lower() == "y"):
                open_masters(MASTERS)
            input("Enter to return to the menu ")
            term.raw()


def die_cleanly(signum, _frame) -> None:
    raise SystemExit(128 + signum)  # lets the `finally` blocks close the SSH sessions


def check_tools(need_ssh: bool) -> None:
    for tool in ("ping",) + (("ssh",) if need_ssh else ()):
        try:
            exe(tool)
            found = WINDOWS or shutil.which(tool) is not None
        except FileNotFoundError:
            found = False
        if not found:
            print(f"warning: `{tool}` not found, so its checks will show as down", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(description="PVE // WATCH: live, read-only Proxmox cluster view for reboots")
    ap.add_argument("--live", action="store_true", help="skip the menu")
    ap.add_argument("--once", action="store_true", help="print one plain snapshot and exit")
    ap.add_argument("--no-cluster", action="store_true", help="no SSH: pings, ports and DNS only")
    ap.add_argument("--demo", action="store_true", help="fake looping data, no config, no SSH")
    ap.add_argument("--config", metavar="FILE", help="config file (default: see --init)")
    ap.add_argument("--init", action="store_true", help="print an example config and exit")
    ap.add_argument("--interval", type=float, default=5.0)
    args = ap.parse_args()
    if args.init:
        print(EXAMPLE_CONFIG, end="")
        return
    if not args.demo:
        path = find_config(args.config)
        if path is None:
            sys.exit("no config found. Run  python pvewatch.py --init > pvewatch.toml  , edit it, and run again "
                     "(or try  --demo  with no config).")
        try:
            configure(load_config(path))
        except ValueError as exc:
            sys.exit(f"config error: {exc}")
    for stream in (sys.stdout, sys.stderr):  # a Windows console or pipe may not be UTF-8; never die on a box character
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    enable_ansi()
    if not args.demo and not args.config:  # an auto-found config picks the hosts we log in to: say which one
        print(f"using config {os.path.abspath(path)!a}", file=sys.stderr)
    want_cluster = not args.no_cluster
    use_ssh = want_cluster and not args.demo
    source = DemoSource() if args.demo else RealSource(want_cluster)
    if not args.once and not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("interactive terminal needed; use --once for a plain snapshot")
    check_tools(use_ssh)
    for name in ('SIGTERM', 'SIGHUP'):  # SIGHUP does not exist on Windows
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), die_cleanly)
    poller = Poller(source, args.interval, want_cluster)
    term, raw = Term(), False
    try:
        if use_ssh:
            open_masters(MASTERS)
        if args.once:
            with ThreadPoolExecutor(max_workers=12) as pool:
                poller._poll(pool)
                if want_cluster:  # a rate needs two samples; Proxmox refreshes its counters about every 10 s
                    time.sleep(1 if args.demo else 10)
                    poller._poll(pool)
            print("\n".join(live_lines(poller, 0.0, 200, False, 100, plain=True)))
            return
        poller.start()
        term.raw()
        raw = True
        intro()
        live(term, poller) if args.live else menu(term, poller, args)
    except KeyboardInterrupt:
        pass
    finally:
        poller.stop()
        if raw:
            term.cooked()
        if use_ssh:
            close_masters(MASTERS)


if __name__ == "__main__":
    main()
