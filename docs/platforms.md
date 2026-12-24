# Platforms

`pvewatch` is one Python file with no dependencies. What differs by system:

| | Linux | macOS | Windows |
|---|---|---|---|
| Python | 3.11+ | 3.11+ | 3.11+ (`py` or `python`) |
| `ping` | `ping -c 1 -W 1` | `ping -c 1 -W 1000` | `ping -n 1 -w 1000` |
| DNS check | built in (UDP), no `dig` needed | same | same |
| SSH | OpenSSH, one reusable session per node | same | OpenSSH client (Windows 10+), **one login per poll** |
| Keys | `termios` | `termios` | `msvcrt` |
| Colour | ANSI | ANSI | ANSI, switched on at start (Windows 10+ console or Windows Terminal) |
| Tested | unit tests in CI, used on a real cluster | unit tests in CI only | unit tests in CI only |

## Windows notes

- OpenSSH on Windows has no ControlMaster, so there is no shared session: every poll opens a fresh SSH login. It must work without a prompt (`BatchMode`), so use a key your `ssh-agent` holds or one without a passphrase. Expect the cluster view to be a little slower and to log a login on the node every few seconds. If that is a problem, use a longer `--interval`.
- Use Windows Terminal or a current console. Very old consoles don't draw colour or box characters.
- `ping` output is read as English text. On a non-English Windows the latency may show as "no reply" even though the node answers; the SSH and web port checks still work.
- Some tests are skipped on Windows (they check Unix file permissions and sockets).

## macOS notes

- `ping` takes its wait in milliseconds, which is why its arguments differ from Linux.
- Python from python.org or Homebrew works. The Xcode command-line Python is often older than 3.11.

## What is honestly unverified

The macOS and Windows code paths are covered by unit tests (including fakes of the Windows keyboard API) and by the CI runners, but nobody has watched a real cluster through them yet. If something is off on your system, open an issue with your OS and Python version.
