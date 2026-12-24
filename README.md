# tui-tools

Small terminal tools for people who run their own servers. Standard-library Python, no dependencies, no telemetry, nothing to install but Python 3.11 or newer.

| Tool | What it does |
|---|---|
| [`tools/pvewatch.py`](tools/pvewatch.py) | A live, **read-only** view of a Proxmox VE cluster while you reboot or update it: node boot phase, every guest and its HA state, quorum, CPU and memory, and receive/transmit throughput (MB/s) per guest, host and cluster. |

## Try it in 10 seconds

No cluster, no config, no network needed:

```bash
python tools/pvewatch.py --demo
```

(`python3` on Linux and macOS, `py` or `python` on Windows.) It plays a looping fake reboot so you can see every screen.

## Use it on your cluster

1. Make sure you can `ssh` to your Proxmox nodes without a password prompt per command (an SSH key, ideally with `ssh-agent`), as an account that may run `pvesh get`.
2. Write a config and edit it:
   ```bash
   python tools/pvewatch.py --init > pvewatch.toml
   ```
   List your nodes, which two to keep SSH sessions to, and (optionally) your DNS resolvers. The file holds names and addresses only, never a password or key. See [`pvewatch.example.toml`](pvewatch.example.toml).
3. Run it:
   ```bash
   python tools/pvewatch.py            # menu
   python tools/pvewatch.py --live     # straight to the live view
   python tools/pvewatch.py --once     # one plain snapshot (two polls, so rates show)
   python tools/pvewatch.py --no-cluster   # pings, ports and DNS only; no SSH at all
   ```

It looks for the config in `--config FILE`, then `$PVEWATCH_CONFIG`, then `./pvewatch.toml`, then your per-user config folder (`~/.config/pvewatch/` on Linux, `~/Library/Application Support/pvewatch/` on macOS, `%APPDATA%\pvewatch\` on Windows).

### Screens

These are the demo's own output (`python tools/pvewatch.py --demo`), a fake cluster whose node `pve3` reboots; regenerate them with `python scripts/make_screenshots.py`.

**Live view:** every node, the throughput box (receive ↓ and transmit ↑ in MB/s per host and for the cluster, with a short history graph) and every guest.

![Live view: nodes, throughput per host and per guest](docs/img/live.svg)

**The same view while `pve3` reboots:** its HA guests fail over to `pve1`, the plain guests go `unknown`, and the event log records each change.

![Live view during a node reboot](docs/img/live-reboot.svg)

**Host focus** (`1`-`9`): one node's boot phase, link latency, uptime, CPU, memory, network sum, HA state, its guests and a timeline.

![Host focus during a reboot](docs/img/host-focus.svg)

**Reboot readiness:** what to check, and the commands it prints but never runs.

![Reboot readiness check](docs/img/readiness.svg)

### What it shows

- **Layer 1, no login needed, keeps working while a node is down:** ping, SSH port, web port and DNS resolvers for every node, and a guess at the boot phase (`DOWN` → `BOOTING` → `JOINING` → `UP`).
- **Layer 2, over SSH:** every guest with its HA state, quorum, the HA master, CPU, memory, uptime, and throughput. Throughput is the change in each guest's `netin`/`netout` counters between polls (1 MB = 10^6 bytes); a host or cluster figure is the sum of its guests, so it leaves out the host's own traffic.
- **Reboot readiness:** checks quorum, that the other nodes and your resolvers are up, lists the HA guests to drain, and **prints** the commands. It never runs them.

Keys: `1`-`9` host focus, `←/→` switch host, `space` pause, `r` refresh, `d` problems only, `b` debug panel, `q` back.

## Safe by design

- On a node it runs only two `pvesh get` calls and an `echo`; a test fails if that changes.
- It polls with SSH `BatchMode`, so it never sits at a password prompt, and asks for no credentials itself.
- Text a node sends back is stripped of terminal escape codes before it is drawn, and a reply of the wrong shape is dropped instead of crashing the screen.
- Config values that reach a command line (node names, addresses, the SSH user) are checked against a strict pattern, and `--` ends the option list before the target.

## Platforms

Linux is the main target. macOS and Windows are supported through the same Python script; see [docs/platforms.md](docs/platforms.md) for what differs and what has and hasn't been verified.

## Current status

- [x] `pvewatch`: layer 1 checks, cluster view, host focus, readiness, throughput, demo mode
- [x] Config file instead of hard-coded hosts
- [x] Pure-Python DNS check (no `dig` needed), per-OS `ping`, Windows keyboard input
- [x] Tests and CI on Linux (Python 3.13 and 3.11), macOS and Windows
- [ ] Run against a live cluster on macOS and Windows
- [ ] Proxmox API-token mode (no SSH)

## Secrets

This project stores and needs none. There are no `secret/<project>/…` Vault paths. It uses your own SSH keys through `ssh`/`ssh-agent`; never put a password, token or private key in `pvewatch.toml` (which is git-ignored anyway). Nothing to rotate. If you add a feature that needs a credential, read it from your secret store at run time, not from a file in this repo.

## Development

```bash
uv sync
uv run pytest -q
uv run ruff check
pre-commit run --all-files    # gitleaks
```

Tests use invented hosts and documentation addresses and never touch a real machine or network. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE).
