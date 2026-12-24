"""Config, DNS, per-platform commands and the Windows paths. Nothing here touches a real host or network."""

from __future__ import annotations

import socket
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pvewatch
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "pvewatch.py"
GOOD = """
name = "lab"
[nodes]
a1 = "192.168.1.11"
a2 = "192.168.1.12"
a3 = "nas.example.com"
[ssh]
hosts = ["a1", "a2"]
user = "admin"
[dns]
resolvers = ["192.168.1.53"]
name = "a1.example.com"
[ports]
web = 8443
"""


def cfg_file(tmp_path, text):
    f = tmp_path / "pvewatch.toml"
    f.write_text(text, encoding="utf-8")
    return str(f)


# ---------- config ----------
def test_example_config_loads_and_is_what_init_prints(tmp_path):
    cfg = pvewatch.load_config(cfg_file(tmp_path, pvewatch.EXAMPLE_CONFIG))
    assert list(cfg["nodes"]) == ["pve1", "pve2", "pve3"]
    out = subprocess.run([sys.executable, "-I", str(SCRIPT), "--init"], capture_output=True, encoding="utf-8", check=True)
    assert out.stdout == pvewatch.EXAMPLE_CONFIG


def test_configure_replaces_the_demo_settings(tmp_path):
    pvewatch.configure(pvewatch.load_config(cfg_file(tmp_path, GOOD)))
    assert pvewatch.NODES == {"a1": "192.168.1.11", "a2": "192.168.1.12", "a3": "nas.example.com"}
    assert pvewatch.MASTERS == ["a1", "a2"] and pvewatch.RESOLVERS == ["192.168.1.53"]
    assert pvewatch.PORTS == {"ssh": 22, "web": 8443} and pvewatch.CLUSTER_NAME == "lab"
    assert pvewatch.ssh_target("a1") == "admin@192.168.1.11"
    assert "cluster lab" in pvewatch.subtitle()


def test_ssh_by_name_leaves_resolving_to_ssh_config(tmp_path):
    pvewatch.configure(pvewatch.load_config(cfg_file(tmp_path, GOOD.replace('user = "admin"', 'by = "name"'))))
    assert pvewatch.ssh_target("a2") == "a2"


def test_default_ssh_hosts_are_the_first_two_nodes(tmp_path):
    pvewatch.configure(pvewatch.load_config(cfg_file(tmp_path, GOOD.replace('hosts = ["a1", "a2"]', ""))))
    assert pvewatch.MASTERS == ["a1", "a2"]


def test_a_config_without_dns_is_fine_and_hides_the_dns_row(tmp_path):
    text = 'name = "x"\n[nodes]\na1 = "192.168.1.11"\n'
    pvewatch.configure(pvewatch.load_config(cfg_file(tmp_path, text)))
    assert pvewatch.RESOLVERS == []
    snap = {"flags": {"a1": (True, True, True)}, "resolvers": {}, "lat": {"a1": (1.0, 1.0, 1.0)},
            "cluster": None, "sessions": {}, "at": 0.0}
    p = pvewatch.Poller(pvewatch.RealSource(False), 5, False)
    p.snap = snap
    assert "DNS" not in "\n".join(pvewatch.live_lines(p, 0.0, 100, False, 100, plain=True))


@pytest.mark.parametrize("text, message", [
    ("not = [valid", "not valid TOML"),
    ("", "[nodes]"),
    ("[nodes]", "[nodes]"),
    ('[nodes]\n"-oProxyCommand=x" = "192.168.1.1"', "plain name"),
    ('[nodes]\n"a b" = "192.168.1.1"', "plain name"),
    ('[nodes]\na = "-oProxyCommand=x"', "plain name"),
    ('[nodes]\na = "bad host"', "plain name"),
    ('[nodes]\na = 5', "plain name"),
    ('[nodes]\n' + "".join(f'n{i} = "10.0.0.{i}"\n' for i in range(10)), "1 to 9"),
    ('[nodes]\na = "10.0.0.1"\n[ssh]\nhosts = ["zzz"]', "names from [nodes]"),
    ('[nodes]\na = "10.0.0.1"\n[ssh]\nhosts = []', "names from [nodes]"),
    ('[nodes]\na = "10.0.0.1"\n[ssh]\nby = "magic"', "address"),
    ('[nodes]\na = "10.0.0.1"\n[ssh]\nuser = "-oFoo"', "account name"),
    ('[nodes]\na = "10.0.0.1"\n[dns]\nresolvers = ["10.0.0.53"]', "name is needed"),
    ('[nodes]\na = "10.0.0.1"\n[dns]\nresolvers = ["x y"]\nname = "a.b"', "resolvers"),
    ('[nodes]\na = "10.0.0.1"\n[ports]\nweb = 99999', "port number"),
    ('[nodes]\na = "10.0.0.1"\n[ports]\nssh = true', "port number"),
    ('[nodes]\na = "10.0.0.1"\n[ssh]\nhosts = "a"', "names from [nodes]"),
])
def test_a_bad_config_is_refused_with_a_message(tmp_path, text, message):
    with pytest.raises(ValueError, match=message.replace("[", r"\[")):
        pvewatch.load_config(cfg_file(tmp_path, text))


def test_a_missing_config_file_is_a_message_not_a_traceback(tmp_path):
    with pytest.raises(ValueError, match="cannot read"):
        pvewatch.load_config(str(tmp_path / "nope.toml"))


def test_control_characters_in_the_cluster_name_are_stripped(tmp_path):
    pvewatch.configure(pvewatch.load_config(cfg_file(tmp_path, GOOD.replace('"lab"', '"la\\u001b[2Jb"'))))
    assert "\x1b" not in pvewatch.CLUSTER_NAME


def test_find_config_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PVEWATCH_CONFIG", raising=False)
    monkeypatch.setattr(pvewatch, "config_dir", lambda: str(tmp_path / "nowhere"))
    assert pvewatch.find_config(None) is None
    (tmp_path / "pvewatch.toml").write_text("x")
    assert pvewatch.find_config(None) == "pvewatch.toml"
    other = tmp_path / "other.toml"
    other.write_text("x")
    monkeypatch.setenv("PVEWATCH_CONFIG", str(other))
    assert pvewatch.find_config(None) == str(other)
    assert pvewatch.find_config("given.toml") == "given.toml"


@pytest.mark.skipif(sys.platform == "win32", reason="Python needs SYSTEMROOT in the environment")
def test_main_without_a_config_says_how_to_make_one(tmp_path):
    out = subprocess.run([sys.executable, "-I", str(SCRIPT), "--once"], capture_output=True, encoding="utf-8",
                         check=False, cwd=tmp_path, env={"PATH": "", "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
                                            "APPDATA": str(tmp_path)})
    assert out.returncode != 0 and "--init" in out.stderr and "--demo" in out.stderr


def test_main_with_a_bad_config_exits_cleanly(tmp_path):
    f = cfg_file(tmp_path, "[nodes]\n")
    out = subprocess.run([sys.executable, "-I", str(SCRIPT), "--once", "--config", f], capture_output=True, encoding="utf-8",
                         check=False)
    assert out.returncode != 0 and "config error" in out.stderr and "Traceback" not in out.stderr


# ---------- ssh command ----------
def test_ssh_calls_end_options_before_the_target(monkeypatch, tmp_path):
    pvewatch.configure(pvewatch.load_config(cfg_file(tmp_path, GOOD)))
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="")

    monkeypatch.setattr(pvewatch.subprocess, "run", run)
    pvewatch.poll_cluster(["a1"])
    cmd = seen[0]
    assert cmd[cmd.index("--") + 1] == "admin@192.168.1.11" and cmd[-1] == pvewatch.REMOTE


def test_without_controlmaster_each_poll_logs_in_alone(monkeypatch):
    monkeypatch.setattr(pvewatch, "USE_MASTERS", False)
    seen = []
    monkeypatch.setattr(pvewatch.subprocess, "run",
                        lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 255, "", ""))
    pvewatch.poll_cluster(["pve1"])
    assert "-S" not in seen[0] and "BatchMode=yes" in seen[0]
    assert pvewatch.open_masters(["pve1"]) == [] and pvewatch.master_up("pve1") is False
    pvewatch.close_masters(["pve1"])
    assert len(seen) == 1  # none of the session helpers ran ssh
    assert pvewatch.RealSource(True).sessions() == {}


# ---------- ping per platform ----------
@pytest.mark.parametrize("plat, expect", [
    ("linux", ["ping", "-c", "1", "-W", "1", "10.0.0.1"]),
    ("darwin", ["ping", "-c", "1", "-W", "1000", "10.0.0.1"]),
    ("win32", ["ping", "-n", "1", "-w", "1000", "10.0.0.1"]),
])
def test_ping_command_per_platform(monkeypatch, plat, expect):
    monkeypatch.setattr(pvewatch.sys, "platform", plat)
    monkeypatch.setattr(pvewatch, "WINDOWS", plat == "win32")
    monkeypatch.setattr(pvewatch, "exe", lambda name: name)  # the lookup has its own tests below
    assert pvewatch.ping_cmd("10.0.0.1") == expect


@pytest.mark.parametrize("out, want", [
    ("64 bytes from 10.0.0.1: icmp_seq=1 ttl=64 time=0.412 ms", 0.412),
    ("Reply from 10.0.0.1: bytes=32 time=12ms TTL=64", 12.0),
    ("Reply from 10.0.0.1: bytes=32 time<1ms TTL=64", 1.0),
    ("Reply from 10.0.0.9: Destination host unreachable.", None),
    ("", None),
])
def test_ping_output_parsing(monkeypatch, out, want):
    monkeypatch.setattr(pvewatch.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, out, ""))
    assert pvewatch.ping_ms("10.0.0.1") == want


def test_a_ping_that_hangs_is_no_reply(monkeypatch):
    def run(*a, **k):
        raise subprocess.TimeoutExpired("ping", 5)

    monkeypatch.setattr(pvewatch.subprocess, "run", run)
    assert pvewatch.ping_ms("10.0.0.1") is None


# ---------- DNS ----------
def reply_for(query: bytes, rcode=0, answers=1, flip_id=False) -> bytes:
    ident = bytes(b ^ 0xFF for b in query[:2]) if flip_id else query[:2]
    return ident + struct.pack(">HHHHH", 0x8180 | rcode, 1, answers, 0, 0) + query[12:]


def test_dns_query_layout():
    q = pvewatch.dns_query("a1.example.com")
    assert q[12:] == b"\x02a1\x07example\x03com\x00" + struct.pack(">HH", 1, 1)
    assert struct.unpack(">HHHHHH", q[:12])[1:] == (0x0100, 1, 0, 0, 0)


@pytest.mark.parametrize("name", ["", "a" * 64 + ".com", "x." * 130 + "com", "bücher.example", "a..b"])
def test_dns_query_refuses_names_it_cannot_encode(name):
    assert pvewatch.dns_query(name) is None


@pytest.mark.parametrize("kw, ok", [({}, True), ({"rcode": 3}, False), ({"answers": 0}, False),
                                    ({"flip_id": True}, False)])
def test_dns_answers(kw, ok):
    q = pvewatch.dns_query("a1.example.com")
    assert pvewatch.dns_answers(q, reply_for(q, **kw)) is ok


def test_dns_answers_rejects_junk():
    q = pvewatch.dns_query("a1.example.com")
    for junk in (b"", b"short", q):  # a copy of the query is not a response
        assert pvewatch.dns_answers(q, junk) is False


def fake_resolver(handler):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(3)

    def serve():
        try:
            data, addr = sock.recvfrom(512)
            for out in handler(data):
                sock.sendto(out, addr)
        except OSError:
            pass

    threading.Thread(target=serve, daemon=True).start()
    return sock


def test_resolves_against_a_real_udp_socket(monkeypatch):
    monkeypatch.setattr(pvewatch, "DNS_NAME", "a1.example.com")
    sock = fake_resolver(lambda q: [reply_for(q)])
    real = socket.getaddrinfo
    monkeypatch.setattr(pvewatch.socket, "getaddrinfo",
                        lambda host, port, **kw: real(host, sock.getsockname()[1], **kw))
    try:
        assert pvewatch.resolves("127.0.0.1") is True
    finally:
        sock.close()


def test_resolves_is_false_for_an_error_answer_and_for_silence(monkeypatch):
    monkeypatch.setattr(pvewatch, "DNS_NAME", "a1.example.com")
    real = socket.getaddrinfo
    for handler in (lambda q: [reply_for(q, rcode=3)], lambda q: []):
        sock = fake_resolver(handler)
        monkeypatch.setattr(pvewatch.socket, "getaddrinfo",
                            lambda host, port, s=sock, **kw: real(host, s.getsockname()[1], **kw))
        try:
            assert pvewatch.resolves("127.0.0.1") is False
        finally:
            sock.close()


def test_resolves_with_an_unresolvable_resolver_name_is_false(monkeypatch):
    monkeypatch.setattr(pvewatch, "DNS_NAME", "a1.example.com")
    assert pvewatch.resolves("no-such-host.invalid") is False


# ---------- Windows paths (exercised with fakes on any OS) ----------
class FakeMsvcrt:
    def __init__(self, chars):
        self.chars = list(chars)

    def kbhit(self):
        return bool(self.chars)

    def getwch(self):
        return self.chars.pop(0)


@pytest.mark.parametrize("chars, key", [("q", "q"), ("\r", "enter"), ("\x1b", "esc"), ("\xe0H", "up"),
                                        ("\x00P", "down"), ("\xe0K", "left"), ("\xe0M", "right"), ("\xe0Z", None)])
def test_windows_keys(monkeypatch, chars, key):
    monkeypatch.setattr(pvewatch, "WINDOWS", True)
    monkeypatch.setattr(pvewatch, "msvcrt", FakeMsvcrt(chars), raising=False)
    t = pvewatch.Term.__new__(pvewatch.Term)
    assert t.key(0.1) == key


def test_windows_key_times_out_with_none(monkeypatch):
    monkeypatch.setattr(pvewatch, "WINDOWS", True)
    monkeypatch.setattr(pvewatch, "msvcrt", FakeMsvcrt(""), raising=False)
    assert pvewatch.Term.__new__(pvewatch.Term).key(0.05) is None


def test_enable_ansi_is_a_no_op_off_windows(monkeypatch):
    monkeypatch.setattr(pvewatch, "WINDOWS", False)
    pvewatch.enable_ansi()


def test_config_dir_per_platform(monkeypatch):
    monkeypatch.setattr(pvewatch, "WINDOWS", True)
    monkeypatch.setenv("APPDATA", "C:/Users/x/AppData/Roaming")
    assert pvewatch.config_dir().replace("\\", "/").endswith("AppData/Roaming/pvewatch")
    monkeypatch.setattr(pvewatch, "WINDOWS", False)
    monkeypatch.setattr(pvewatch.sys, "platform", "darwin")
    assert pvewatch.config_dir().endswith("Library/Application Support/pvewatch")
    monkeypatch.setattr(pvewatch.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/xdg")
    assert pvewatch.config_dir().replace("\\", "/") == "/xdg/pvewatch"


def test_unix_only_modules_are_imported_only_off_windows():
    """A Windows interpreter has no termios or tty: no unconditional top-level import may need them."""
    import ast

    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    top = {a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names}
    assert not top & {"termios", "tty", "select", "msvcrt"}
    guarded = next(n for n in tree.body if isinstance(n, ast.If) and getattr(n.test, "id", "") == "WINDOWS")
    assert [a.name for n in guarded.body if isinstance(n, ast.Import) for a in n.names] == ["msvcrt"]
    assert {a.name for n in guarded.orelse if isinstance(n, ast.Import) for a in n.names} == {"select", "termios", "tty"}


def test_output_survives_a_console_that_is_not_utf8():
    """A Windows console or pipe often uses cp1252, which cannot encode the box characters."""
    import os

    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    r = subprocess.run([sys.executable, str(SCRIPT), "--demo", "--once"], capture_output=True, env=env,
                       timeout=30, check=False)
    assert r.returncode == 0 and b"Traceback" not in r.stderr and b"THROUGHPUT" in r.stdout


# ---------- security review fixes (#3) ----------
@pytest.mark.parametrize("bad", ["::1%$(id)", "::1%;touch x", "::1%x\x1b[2J", "::1% x", "::1%", "192.168.1.1%eth0",
                                 "host%eth0", "::1%" + "a" * 33, "::1%a%b"])
def test_scope_ids_are_plain_or_refused(bad):
    assert pvewatch.host_ok(bad) is False


@pytest.mark.parametrize("good", ["::1", "fe80::1%eth0", "fe80::1%12", "192.168.1.1", "nas.example.com", "pve1"])
def test_good_hosts_still_pass(good):
    assert pvewatch.host_ok(good) is True


def test_a_hostile_config_scope_id_is_refused(tmp_path):
    text = '[nodes]\na = "::1%$(touch pwned)"\n'
    with pytest.raises(ValueError, match="plain name"):
        pvewatch.load_config(cfg_file(tmp_path, text))


def test_ssh_hosts_with_a_non_string_is_a_config_error_not_a_crash(tmp_path):
    with pytest.raises(ValueError, match="names from"):
        pvewatch.load_config(cfg_file(tmp_path, '[nodes]\na = "10.0.0.1"\n[ssh]\nhosts = [[1]]'))


def test_printed_commands_quote_the_target(monkeypatch):
    monkeypatch.setitem(pvewatch.NODES, "pve3", "fe80::1%eth0")
    _, _, cmds = pvewatch.readiness("pve3", snap_at_demo())
    assert all("$(" not in c and ";" not in c for c in cmds)
    monkeypatch.setattr(pvewatch, "SSH_USER", "a b")  # cannot happen via the config, but the quoting must hold
    _, _, cmds = pvewatch.readiness("pve3", snap_at_demo())
    assert any("'a b@fe80::1%eth0'" in c for c in cmds)


def snap_at_demo(e=1):
    src = pvewatch.DemoSource()
    src._e = lambda: e
    flags, res, lat = src.net(None)
    return {"flags": flags, "resolvers": res, "lat": lat, "cluster": src.cluster(), "sessions": {}, "at": 0.0}


HOSTILE = [
    {"type": "qemu", "vmid": 1, "node": "pve1", "name": "ok", "status": "running"},
    {"type": "qemu", "vmid": 2, "node": 5, "name": "numeric-node", "status": "running"},
    {"type": "lxc", "vmid": 3, "node": {}, "name": ["x"], "status": 7},
    {"type": "lxc", "vmid": True, "node": "pve1"},
    {"type": "qemu", "vmid": 4, "node": "pve1"},  # no name at all
    {"type": "node", "node": "pve1", "status": None, "uptime": 1e999, "cpu": float("nan")},
]


def test_hostile_json_cannot_crash_the_screens(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out, ha = pvewatch.normalise(HOSTILE, [{"type": "service", "sid": ["x"], "node": {}, "state": [1]},
                                           {"type": "lrm", "node": "pve1", "status": {"a": 1}}, "junk"])
    assert [g["vmid"] for g in out if g["type"] != "node"] == [1, 4]  # a guest whose node is not text is dropped
    assert all(isinstance(g["name"], str) for g in out if g["type"] != "node")
    assert all(all(isinstance(v, (str, int, float, bool, type(None))) for v in e.values()) for e in ha)
    cluster = ("pve1", out, ha)
    assert pvewatch.ha_services(ha) == {}
    node = next(r for r in out if r["type"] == "node")
    assert node["uptime"] == 0.0 and node["cpu"] == 0.0 and node["status"] == ""
    snap = {"flags": {"pve1": (True, True, True)}, "resolvers": {}, "lat": {"pve1": (1.0, 1.0, 1.0)},
            "cluster": cluster, "sessions": {}, "at": 0.0, "rates": {}}
    p = pvewatch.Poller(pvewatch.RealSource(False), 5, True)
    p.snap = snap
    assert pvewatch.live_lines(p, 0.0, 100, False, 100, plain=True)
    assert pvewatch.host_lines(p, "pve1", 0.0, 60, 100, True)
    assert pvewatch.readiness("pve1", snap)[0] in ("READY", "NOT READY", "DRAIN FIRST")


@pytest.mark.parametrize("v", [float("inf"), float("-inf"), float("nan"), 1e999])
def test_num_is_always_finite(v):
    assert pvewatch.num(v) == 0.0


def test_an_oversized_or_deeply_nested_reply_is_skipped_not_crashed(monkeypatch):
    big = "[" + "0," * 10 + "0]\n@@SPLIT@@\n[]" + " " * (pvewatch.MAX_REPLY + 1)
    deep = "[" * 100000 + "]" * 100000 + "\n@@SPLIT@@\n[]"
    for payload in (big, deep):
        monkeypatch.setattr(pvewatch.subprocess, "run",
                            lambda cmd, payload=payload, **kw: subprocess.CompletedProcess(cmd, 0, payload, ""))
        assert pvewatch.poll_cluster(["pve1"]) is None


# ---------- Windows: never run a program from the current directory ----------
def fake_program(folder, name):
    """An executable file the way this OS names one (Windows finds programs by extension)."""
    path = folder / (name + ".exe" if sys.platform == "win32" else name)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_windows_lookup_skips_the_current_directory(monkeypatch, tmp_path):
    import os
    here, safe = tmp_path / "here", tmp_path / "safe"
    here.mkdir()
    safe.mkdir()
    fake_program(here, "ping")
    wanted = fake_program(safe, "ping")
    monkeypatch.setattr(pvewatch, "WINDOWS", True)
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(here), str(safe)]))
    assert os.path.normcase(pvewatch.exe("ping")) == os.path.normcase(str(wanted))


def test_windows_lookup_fails_closed_instead_of_using_the_current_directory(monkeypatch, tmp_path):
    import os
    fake_program(tmp_path, "ssh")
    monkeypatch.setattr(pvewatch, "WINDOWS", True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(tmp_path)]))
    with pytest.raises(FileNotFoundError):
        pvewatch.exe("ssh")
    assert pvewatch.ping_ms("10.0.0.1") is None  # no ping on the PATH: no reply, not a crash or a local exe
    assert pvewatch.master_up("pve1") is False


def test_exe_is_the_plain_name_off_windows(monkeypatch):
    monkeypatch.setattr(pvewatch, "WINDOWS", False)
    assert pvewatch.exe("ping") == "ping"


# ---------- DNS: only the resolver we asked may answer ----------
def test_a_reply_from_another_source_is_ignored(monkeypatch):
    monkeypatch.setattr(pvewatch, "DNS_NAME", "a1.example.com")
    resolver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    resolver.bind(("127.0.0.1", 0))
    resolver.settimeout(3)
    spoofer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    spoofer.bind(("127.0.0.1", 0))

    def serve():
        try:
            data, addr = resolver.recvfrom(512)
            spoofer.sendto(reply_for(data), addr)  # a good-looking answer, from the wrong port
        except OSError:
            pass

    threading.Thread(target=serve, daemon=True).start()
    real = socket.getaddrinfo
    monkeypatch.setattr(pvewatch.socket, "getaddrinfo",
                        lambda host, port, **kw: real(host, resolver.getsockname()[1], **kw))
    try:
        assert pvewatch.resolves("127.0.0.1") is False
    finally:
        resolver.close()
        spoofer.close()


def test_main_says_which_config_it_auto_loaded(tmp_path):
    (tmp_path / "pvewatch.toml").write_text(pvewatch.EXAMPLE_CONFIG, encoding="utf-8")
    out = subprocess.run([sys.executable, "-I", str(SCRIPT), "--once", "--no-cluster"], capture_output=True,
                         encoding="utf-8", check=False, cwd=tmp_path, timeout=60)
    assert "using config" in out.stderr and "pvewatch.toml" in out.stderr
