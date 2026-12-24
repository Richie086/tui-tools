"""pvewatch: the reboot monitor's logic, its failure handling, and its read-only guarantee.

Nothing here touches a real host: subprocess is faked, and the scripts run with no terminal.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pvewatch
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "pvewatch.py"
ALL_UP = (True, True, True)
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs OpenSSH ControlMaster, chmod or symlinks")


class FixedDemo(pvewatch.DemoSource):
    """The demo timeline frozen at second `e`."""

    def __init__(self, e: float):
        super().__init__()
        self.e = e

    def _e(self) -> float:
        return self.e


def snap_at(e: float, resolvers: dict | None = None) -> dict:
    src = FixedDemo(e)
    flags, res, lat = src.net(None)
    return {"flags": flags, "resolvers": resolvers or res, "lat": lat, "cluster": src.cluster(),
            "sessions": src.sessions(), "at": 0.0}


# ---------- boot phase ----------
@pytest.mark.parametrize(
    ("flags", "cstatus", "lrm", "label"),
    [
        ((False, False, False), "offline", "", "DOWN"),
        ((True, False, False), "offline", "", "BOOTING"),
        ((True, True, False), "offline", "", "BOOTING"),
        ((True, True, True), "offline", "", "JOINING"),
        ((True, True, True), "online", "pve3 (maintenance mode, x)", "MAINTENANCE"),
        ((True, True, True), "online", "pve3 (idle, x)", "UP"),
        ((True, True, True), "-", "", "UP"),
    ],
)
def test_phase(flags, cstatus, lrm, label):
    assert pvewatch.phase(flags, cstatus, lrm)[0] == label


@pytest.mark.parametrize(("e", "label"), [(1, "UP"), (10, "MAINTENANCE"), (20, "DOWN"), (46, "BOOTING"),
                                          (50, "JOINING"), (60, "UP")])
def test_demo_reboot_walks_through_the_phases(e, label):
    snap = snap_at(e)
    status = pvewatch.split_resources(snap["cluster"])[0]["pve3"]["status"]
    assert pvewatch.phase(snap["flags"]["pve3"], status, pvewatch.lrm_text(snap["cluster"], "pve3"))[0] == label


# ---------- event levels and HA parsing ----------
@pytest.mark.parametrize(
    ("text", "lvl"),
    [("ping=up ssh=DOWN web=up", "bad"), ("quorum", "warn"), ("NO", "bad"), ("UNAVAILABLE", "bad"),
     ("running on pve1, ha started", "good"), ("online", "good"), ("stopped on pve3, ha migrate", "bad"),
     ("running on pve2, ha migrate", "good"), ("JOINING", "warn")],
)
def test_level(text, lvl):
    assert pvewatch.level(text) == lvl


def test_ha_services_reads_sid_and_falls_back_to_id():
    ha = [{"type": "service", "sid": "ct:102", "state": "started", "node": "pve3"},
          {"type": "service", "id": "service:ct:103", "state": "migrate", "node": "pve1"},
          {"type": "lrm", "node": "pve1", "status": "x"}, {"type": "quorum", "quorate": 1}]
    assert pvewatch.ha_services(ha) == {"ct:102": ("started", "pve3"), "ct:103": ("migrate", "pve1")}


def test_malformed_cluster_data_does_not_crash():
    assert pvewatch.ha_services([{"type": "service"}, {}]) == {}
    assert pvewatch.split_resources(None) == ({}, [])
    assert pvewatch.lrm_text(None, "pve1") == ""
    assert pvewatch.lrm_text(("x", [], [{"type": "lrm"}]), "pve1") == ""


def test_snapshot_keys_flags_a_missing_cluster_view():
    keys = pvewatch.snapshot_keys({"pve1": ALL_UP}, {"192.168.1.53": True}, None, want_cluster=True)
    assert keys["cluster view"] == "UNAVAILABLE"
    assert keys["phase pve1"] == "UP"
    assert "cluster view" not in pvewatch.snapshot_keys({"pve1": ALL_UP}, {}, None, want_cluster=False)


# ---------- reboot readiness ----------
def test_readiness_asks_for_a_drain_when_ha_guests_are_on_the_node():
    verdict, items, cmds = pvewatch.readiness("pve3", snap_at(1))
    assert verdict == "DRAIN FIRST"
    assert cmds[0].endswith("node-maintenance enable pve3'")
    assert cmds[1] == "ssh 192.168.1.13 reboot"
    assert any("will go down" in text for _, text in items)


def test_readiness_is_ready_once_the_node_is_drained():
    assert pvewatch.readiness("pve3", snap_at(10))[0] == "READY"


def test_readiness_refuses_when_another_node_is_down():
    verdict, items, _ = pvewatch.readiness("pve2", snap_at(20))
    assert verdict == "NOT READY"
    assert any("pve3 is NOT fully up" in text for _, text in items)


def test_readiness_refuses_when_a_dns_resolver_is_silent():
    snap = snap_at(1, resolvers={"192.168.1.53": True, "192.168.1.54": False})
    assert pvewatch.readiness("pve3", snap)[0] == "NOT READY"


def test_readiness_refuses_without_quorum():
    snap = snap_at(1)
    snap["cluster"][2][0]["quorate"] = 0
    assert pvewatch.readiness("pve3", snap)[0] == "NOT READY"


def test_readiness_without_a_cluster_view_is_unknown_and_gives_no_commands():
    snap = snap_at(1)
    snap["cluster"] = None
    assert pvewatch.readiness("pve3", snap) == ("UNKNOWN", [("bad", "no cluster view: open the SSH sessions first")], [])


# ---------- the SSH poll: failures and the read-only guarantee ----------
def fake_run(monkeypatch, outcomes):
    """Replace subprocess.run; `outcomes` is a list of results or exceptions, used in order."""
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        out = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(pvewatch.subprocess, "run", run)
    return calls


def good_output() -> str:
    res = [{"type": "node", "node": "pve1", "status": "online"}]
    ha = [{"type": "quorum", "quorate": 1}]
    return json.dumps(res) + "\n@@SPLIT@@\n" + json.dumps(ha)


def done(rc=0, out="") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, stdout=out, stderr="")


def test_poll_cluster_returns_the_first_session_that_answers(monkeypatch):
    calls = fake_run(monkeypatch, [done(255), done(0, good_output())])
    via, res, ha = pvewatch.poll_cluster(["pve1", "pve2"])
    assert via == "pve2"
    assert res[0]["node"] == "pve1"
    assert ha == [{"type": "quorum", "quorate": 1}]
    assert len(calls) == 2


@pytest.mark.parametrize(
    "outcome",
    [done(255), done(0, "not json"), done(0, "[] no marker"), done(0, "x\n@@SPLIT@@\ny"),
     subprocess.TimeoutExpired("ssh", 12), OSError("no ssh")],
)
def test_poll_cluster_gives_none_on_every_failure(monkeypatch, outcome):
    fake_run(monkeypatch, [outcome])
    assert pvewatch.poll_cluster(["pve1", "pve2"]) is None


@posix_only
def test_poll_cluster_never_prompts_and_only_reads(monkeypatch):
    calls = fake_run(monkeypatch, [done(0, good_output())])
    pvewatch.poll_cluster(["pve1"])
    args = calls[0][0]
    assert "BatchMode=yes" in args
    assert "ControlMaster=no" in args
    remote = args[-1]
    assert remote == pvewatch.REMOTE
    for cmd in (c.strip() for c in remote.split(";")):
        assert cmd.startswith(("pvesh get ", "echo ")), cmd
    for word in ("create", "delete", "set ", "reboot", "shutdown", "ha-manager", "rm ", " > "):
        assert word not in remote


@posix_only
def test_ssh_sessions_are_opened_in_a_private_directory():
    assert os.path.basename(pvewatch.SOCK_DIR) == f"pvewatch-{pvewatch._uid()}"
    assert len(pvewatch.socket_path("pve1")) < 100  # the limit for a unix socket path is about 107
    assert "pve1" in pvewatch.socket_path("pve1")


# ---------- poller ----------
class ScriptedSource:
    name = "test"

    def __init__(self, steps):
        self.steps = list(steps)
        self.cur = None

    def net(self, pool):
        self.cur = self.steps.pop(0)
        if isinstance(self.cur, Exception):
            raise self.cur
        flags = {"pve1": self.cur}
        return flags, {"192.168.1.53": True}, {"pve1": (None, None, None)}

    def cluster(self):
        return None

    def sessions(self):
        return {}


def make_poller(steps) -> pvewatch.Poller:
    return pvewatch.Poller(ScriptedSource(steps), 5, want_cluster=False)


def test_poller_logs_changes_and_times_a_reboot():
    p = make_poller([ALL_UP, (False, False, False), ALL_UP])
    for _ in range(3):
        p._poll(None)
    texts = [t for _, _, t in p.events]
    assert any(t.startswith("node pve1: ping=up ssh=up web=up") and "DOWN" in t for t in texts)
    assert any(t.startswith("phase pve1: DOWN") and t.endswith("UP") for t in texts)
    assert "pve1" in p.back_after
    assert "pve1" not in p.down_since


def test_poller_shows_an_error_instead_of_dying():
    p = make_poller([RuntimeError("boom")])
    p._poll(None)
    assert p.stats["errors"] == 1
    assert "boom" in p.stats["last_error"]
    assert p.events[-1][1] == "bad"
    assert p.snap is None


# ---------- drawing helpers ----------
def test_box_lines_all_have_the_same_width_and_hold_the_title():
    lines = pvewatch.box("NODES", ["short", "a much longer line " * 10], 60)
    assert {pvewatch.vlen(ln) for ln in lines} == {60}
    assert "NODES" in lines[0]


def test_clip_and_pad_ignore_colour_codes():
    painted = "\x1b[31mred text\x1b[0m"
    assert pvewatch.vlen(painted) == 8
    assert pvewatch.vlen(pvewatch.pad(painted, 20)) == 20
    assert pvewatch.vlen(pvewatch.clip(painted, 3)) == 3


def test_colour_is_off_without_a_terminal():
    assert not pvewatch.color_on()
    assert pvewatch.paint("x", pvewatch.RED) == "x"


# ---------- running the script ----------
def run_script(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, encoding="utf-8", timeout=60, check=False)


def test_no_terminal_refuses_before_opening_any_ssh_session(tmp_path):
    f = tmp_path / "pvewatch.toml"
    f.write_text(pvewatch.EXAMPLE_CONFIG, encoding="utf-8")
    r = run_script("--config", str(f))
    assert r.returncode != 0
    assert "interactive terminal needed" in r.stderr
    assert "Opening a session" not in r.stdout


def test_demo_snapshot_needs_no_network_or_ssh():
    r = run_script("--demo", "--once")
    assert r.returncode == 0, r.stderr
    for part in ("STATUS", "NODES", "GUESTS", "EVENTS", "desktop-01", "pve3"):
        assert part in r.stdout
    assert "Opening a session" not in r.stdout


# ---------- review fixes ----------
def test_remote_command_is_two_pvesh_gets_and_an_echo_marker():
    parts = [c.strip() for c in pvewatch.REMOTE.split(";")]
    assert [c.split()[0] for c in parts] == ["pvesh", "echo", "pvesh"]
    assert all(c.startswith("pvesh get ") for c in parts if c.startswith("pvesh"))


@pytest.mark.parametrize(
    "payload",
    [
        ('{"not": "a list"}', "[]"),
        ("[]", '"a string"'),
        ("[1, null, \"x\", []]", "[null, 5]"),
        ('[{"type": "node"}, {"type": "lxc"}, {"type": "lxc", "vmid": "102"}]', "[{}]"),
    ],
)
def test_wrong_shaped_payloads_never_reach_the_screens(monkeypatch, payload):
    fake_run(monkeypatch, [done(0, payload[0] + "\n@@SPLIT@@\n" + payload[1])])
    got = pvewatch.poll_cluster(["pve1"])
    if got is not None:
        assert got[1] == []
        assert all(isinstance(e, dict) for e in got[2])


def test_odd_numbers_and_escape_sequences_are_cleaned_and_still_render(monkeypatch):
    res = [{"type": "node", "node": "pve1\x1b[2J", "status": "online", "cpu": "lots", "mem": None, "maxmem": True,
            "uptime": "n/a"},
           {"type": "lxc", "vmid": 102, "name": "evil\x1b]0;pwned\x07", "node": "pve1", "status": "running",
            "cpu": [], "mem": {}, "maxmem": "x"}]
    ha = [{"type": "lrm", "node": "pve1", "status": "pve1 (idle\x1b[31m)"}]
    fake_run(monkeypatch, [done(0, json.dumps(res) + "\n@@SPLIT@@\n" + json.dumps(ha))])
    via, res2, ha2 = pvewatch.poll_cluster(["pve1"])
    assert "\x1b" not in json.dumps(res2) + json.dumps(ha2)
    assert res2[1]["name"] == "evil]0;pwned"
    assert res2[0]["cpu"] == 0.0
    snap = {"flags": {"pve1": ALL_UP}, "resolvers": {}, "lat": {"pve1": (1.0, 1.0, 1.0)},
            "cluster": (via, res2, ha2), "sessions": {}, "at": 0.0}
    p = make_poller([])
    p.snap = snap
    assert pvewatch.live_lines(p, 0.0, 50, False, 100, plain=True)
    assert pvewatch.host_lines(p, "pve1", 0.0, 50, 100, True)


def test_a_payload_that_raises_is_shown_as_an_error_and_the_thread_survives():
    class Bad(ScriptedSource):
        def cluster(self):
            raise KeyError("node")

    p = pvewatch.Poller(Bad([ALL_UP]), 5, want_cluster=True)
    p._poll(None)
    assert p.stats["errors"] == 1
    assert "KeyError" in p.stats["last_error"]


@posix_only
def test_the_session_directory_is_created_private(monkeypatch, tmp_path):
    monkeypatch.setattr(pvewatch, "SOCK_DIR", str(tmp_path / "pvewatch"))
    pvewatch.ensure_sock_dir()
    assert (tmp_path / "pvewatch").stat().st_mode & 0o777 == 0o700
    pvewatch.ensure_sock_dir()  # an existing private directory is fine


@posix_only
def test_a_session_directory_open_to_others_is_refused(monkeypatch, tmp_path):
    d = tmp_path / "pvewatch"
    d.mkdir()
    d.chmod(0o755)
    monkeypatch.setattr(pvewatch, "SOCK_DIR", str(d))
    with pytest.raises(SystemExit, match="refusing"):
        pvewatch.ensure_sock_dir()


@posix_only
def test_a_symlinked_session_directory_is_refused(monkeypatch, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    link = tmp_path / "pvewatch"
    link.symlink_to(target)
    monkeypatch.setattr(pvewatch, "SOCK_DIR", str(link))
    with pytest.raises(SystemExit, match="refusing"):
        pvewatch.ensure_sock_dir()


@posix_only
def test_open_masters_reports_the_hosts_that_did_not_open(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(pvewatch, "SOCK_DIR", str(tmp_path / "pvewatch"))
    monkeypatch.setattr(pvewatch, "master_up", lambda host: False)
    fake_run(monkeypatch, [done(255)])
    assert pvewatch.open_masters(["pve1", "pve2"]) == ["pve1", "pve2"]
    assert "No session to pve1" in capsys.readouterr().err


@posix_only
def test_open_masters_skips_a_session_that_is_already_open(monkeypatch, tmp_path):
    monkeypatch.setattr(pvewatch, "SOCK_DIR", str(tmp_path / "pvewatch"))
    monkeypatch.setattr(pvewatch, "master_up", lambda host: True)
    calls = fake_run(monkeypatch, [done(0)])
    assert pvewatch.open_masters(["pve1"]) == []
    assert calls == []


def test_a_missing_ping_binary_means_no_reply_not_a_crash(monkeypatch):
    fake_run(monkeypatch, [FileNotFoundError("ping")])
    assert pvewatch.ping_ms("192.168.1.11") is None


@pytest.mark.parametrize("signum", [signal.SIGTERM] + ([signal.SIGHUP] if hasattr(signal, "SIGHUP") else []))
def test_termination_signals_unwind_so_the_sessions_get_closed(signum):
    with pytest.raises(SystemExit) as exc:
        pvewatch.die_cleanly(signum, None)
    assert exc.value.code == 128 + signum


def test_readiness_refuses_when_the_node_itself_is_not_up():
    verdict, items, _ = pvewatch.readiness("pve3", snap_at(20))
    assert verdict == "NOT READY"
    assert any("pve3 itself is not fully up" in text for _, text in items)


# ---------- throughput ----------
def g(vmid, node="pve1", rx=0.0, tx=0.0, kind="qemu"):
    return {"type": kind, "vmid": vmid, "node": node, "netin": rx, "netout": tx}


def test_rate_is_the_counter_delta_over_the_time():
    _, prev = pvewatch.compute_rates({}, [g(100, rx=1e6, tx=0)], 100.0)
    rates, _ = pvewatch.compute_rates(prev, [g(100, rx=11e6, tx=2e6)], 105.0)
    assert rates["vm:100"] == (2e6, 4e5)


def test_first_sample_has_no_rate():
    rates, prev = pvewatch.compute_rates({}, [g(100, rx=5e9)], 100.0)
    assert rates == {} and "vm:100" in prev


def test_counter_reset_after_a_restart_is_not_a_negative_rate():
    _, prev = pvewatch.compute_rates({}, [g(100, rx=9e9, tx=9e9)], 100.0)
    rates, prev = pvewatch.compute_rates(prev, [g(100, rx=1e3, tx=1e3)], 105.0)
    assert rates == {}
    rates, _ = pvewatch.compute_rates(prev, [g(100, rx=1e3 + 5e6, tx=1e3)], 110.0)
    assert rates["vm:100"] == (1e6, 0.0)  # and it recovers on the next poll


def test_a_guest_that_moved_node_is_not_compared_with_the_old_node():
    _, prev = pvewatch.compute_rates({}, [g(100, "pve3", rx=1e6)], 100.0)
    rates, _ = pvewatch.compute_rates(prev, [g(100, "pve1", rx=9e9)], 105.0)
    assert rates == {}


@pytest.mark.parametrize("bad", [None, -5, "12", True, float("nan"), float("inf"), [1]])
def test_a_bad_counter_is_dropped_by_normalise(bad):
    res = [{"type": "qemu", "vmid": 100, "node": "pve1", "netin": bad, "netout": 7}]
    out, _ = pvewatch.normalise(res, [])
    assert out[0]["netin"] is None and out[0]["netout"] == 7.0
    rates, _ = pvewatch.compute_rates({}, out, 100.0)
    assert rates == {}  # a guest missing either counter is skipped, not read as 0


def test_a_clock_that_did_not_advance_gives_no_rate():
    _, prev = pvewatch.compute_rates({}, [g(100, rx=1e6)], 100.0)
    for now in (100.0, 99.0):
        assert pvewatch.compute_rates(prev, [g(100, rx=9e6)], now)[0] == {}


def test_an_unchanged_counter_keeps_the_last_rate_then_goes_to_zero():
    _, prev = pvewatch.compute_rates({}, [g(100, rx=0)], 100.0)
    r, prev = pvewatch.compute_rates(prev, [g(100, rx=10e6)], 110.0)
    assert r["vm:100"][0] == 1e6
    r, prev = pvewatch.compute_rates(prev, [g(100, rx=10e6)], 115.0)  # pvestatd had not refreshed yet
    assert r["vm:100"][0] == 1e6
    r, _ = pvewatch.compute_rates(prev, [g(100, rx=10e6)], 126.0)  # genuinely idle
    assert r["vm:100"] == (0.0, 0.0)


def test_sums_per_host_and_cluster():
    guests = [g(100, "pve1"), g(101, "pve1"), g(102, "pve2"), g(103, "pve3")]
    rates = {"vm:100": (1e6, 1e5), "vm:101": (2e6, 2e5), "vm:102": (4e6, 4e5)}
    assert pvewatch.sum_rates(rates, guests, "pve1") == pytest.approx((3e6, 3e5))
    assert pvewatch.sum_rates(rates, guests) == pytest.approx((7e6, 7e5))
    assert pvewatch.sum_rates(rates, guests, "pve3") is None  # a guest there, but no rate: unknown
    assert pvewatch.sum_rates(rates, guests, "pve9") == (0, 0)  # nothing there: really 0


def test_mbps_formats_and_dashes():
    assert pvewatch.mbps(2.5e6).strip() == "2.50"
    assert pvewatch.mbps(None).strip() == "-"


def test_live_view_shows_throughput_per_guest_host_and_cluster(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    snap = snap_at(5)
    snap["rates"] = {pvewatch.sid_of(x): (3e6, 1e6) for x in pvewatch.split_resources(snap["cluster"])[1]}
    p = pvewatch.Poller(FixedDemo(5), 5, True)
    p.snap = snap
    text = "\n".join(pvewatch.live_lines(p, 0.0, 200, False, 100, plain=True))
    assert "THROUGHPUT" in text and "cluster total" in text
    assert "↓ 3.00 ↑ 1.00" in text  # a guest row
    assert "↓39.00 ↑13.00" in text  # 13 guests: the cluster total
    host = "\n".join(pvewatch.host_lines(p, "pve3", 0.0, 60, 100, False))
    assert "sum of its guests" in host and "↓24.00 ↑ 8.00" in host  # 8 guests on pve3


def test_live_view_without_rates_shows_dashes_not_a_crash(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    p = pvewatch.Poller(FixedDemo(5), 5, True)
    p.snap = snap_at(5)  # no "rates" key at all
    text = "\n".join(pvewatch.live_lines(p, 0.0, 200, False, 100, plain=True))
    assert "no rate yet" in text and "-" in text


def test_demo_once_prints_real_rates_after_two_polls():
    out = subprocess.run([sys.executable, "-I", str(SCRIPT), "--demo", "--once"], capture_output=True,
                         encoding="utf-8", timeout=30, check=True, env={**os.environ, "NO_COLOR": "1"}).stdout
    row = next(ln for ln in out.splitlines() if "cluster total" in ln)
    assert "-" not in row.split("MB/s")[0].replace("cluster total", "")  # real numbers, not dashes
