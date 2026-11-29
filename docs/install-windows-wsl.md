# Installing the Agent Terminal Suite on Windows (via WSL2)

**The intended Windows path is WSL2 (not tested yet) — a real Linux kernel hosted by Windows.**
You run the suite as Linux software; you use it from your normal Windows browser. There is no native
Windows build, no X server, and no GUI-in-Linux involved.

> ### What this page claims, and what it does not
>
> No one has run this suite on real Windows or WSL2 hardware yet. Every runtime claim below
> is either **tested on Linux**, **source-backed** (Microsoft's and OpenAI's own documentation), or **labelled untested**.
> `suitectl doctor` is the authority on which is which — see [§4](#4-honesty-what-is-actually-proven).
> Nothing here says "should work".

---

## 1. Requirements and installing WSL2

| Requirement | Why |
|---|---|
| Windows 10 version 2004 (build 19041) or later, or Windows 11 | WSL2 needs the virtual-machine platform shipped in 2004+ |
| Virtualization enabled in BIOS/UEFI | WSL2 is a lightweight VM; without hardware virtualization it cannot start |
| ~15 GB free disk on the Linux side | venvs, model assets and caches live inside the checkout |
| CUDA tiers only: Windows 11 (or Win10 Insider), NVIDIA driver R495+, Pascal or newer | source-backed: NVIDIA's CUDA-on-WSL requirements (synthesis §2.3) |

### Fresh install

Open **PowerShell as Administrator** (right-click → *Run as administrator*) and run:

```powershell
wsl --install
```

This installs WSL2 plus Ubuntu and sets WSL2 as the default version. **Reboot when it asks.**
After the reboot, Ubuntu finishes setup and asks for a UNIX username and password — that
account is your Linux user, unrelated to your Windows account.

The admin step and the reboot are real; we print the literal commands instead of hiding them
behind a silent installer.

### If you already have WSL

Check what you have — this matters more than anything else on this page:

```powershell
wsl -l -v
```

```
  NAME      STATE           VERSION
* Ubuntu    Running         2          <- version 2: good
  Legacy    Stopped         1          <- version 1: NOT supported, see below
```

Read the **VERSION** column. **Version 2 is required.** WSL1 is a syscall-translation layer
with no Linux kernel; the sandbox this suite jails agents with does not work there
([§5](#5-warning-virtualbox-cannot-host-wsl2)). Upgrade an existing distro in place:

```powershell
wsl --set-version <distro> 2      # e.g. wsl --set-version Ubuntu 2
wsl --set-default-version 2       # so future distros are WSL2 too
```

The conversion takes a while and keeps your files. If `wsl --set-version` reports that the
virtual machine platform is missing, enable it (admin PowerShell) and reboot:

```powershell
dism.exe /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart
```

---

## 2. Put the checkout under `~`, never under `/mnt/c`

**Hard rule: the checkout lives in your Linux home directory (ext4). Not `/mnt/c`, not
`/mnt/d`, not any Windows drive.**

WSL2 reaches Windows drives through a **9p network file-system**, not through ext4. Two
consequences, both of which hit this suite specifically:

* **I/O is slow.** Every venv build, model load, git operation and transcript read crosses
  the 9p protocol. Both Microsoft ("store your project files on the same operating system as
  the tools you plan to use") and OpenAI's WSL guidance ("keep your repositories under your
  Linux home directory… for faster I/O and fewer symlink and permission issues") say the same
  thing, independently (synthesis §2.3, TRIANGULATED).
* **File-watching is unreliable.** inotify events do not propagate dependably across 9p. The
  crew engine watches worktrees and the train conveyor watches its store — a missed event is
  a crew that silently never advances. *(This specific propagation claim is ASSUMED, not
  source-backed — synthesis §4 item 9. The ext4 rule is the mitigation, not a fix.)*

So, inside WSL:

```bash
cd ~                      # /home/<you> — ext4, inside the VM
mkdir -p code && cd code
```

`suitectl doctor` checks this for you on WSL and warns if the checkout is on a Windows
drive — see [§6](#doctor-warns-that-the-checkout-is-on-a-windows-drive).

You can still edit with a Windows IDE: VS Code's **WSL remote** extension (`code .` from
inside WSL) is the supported route, or browse `\\wsl.localhost\Ubuntu\home\<you>\` from
Explorer. What you must not do is put the *checkout itself* on the Windows side.

---

## 3. Install and run the suite

Everything from here runs **inside WSL** (open the "Ubuntu" app, or run `wsl` from PowerShell).

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip python3-psutil git \
  bubblewrap curl ca-certificates
python3 --version        # must be 3.11 or newer (suitectl's floor — stdlib tomllib)
```

`python3-psutil` is required on the **host** Python: `suitectl` imports it before any
component `.venv` exists. `./setup.sh` will try to bootstrap it if missing; installing
the distro package is the reliable path.

> Ubuntu 22.04 ships Python 3.10, which is **below the floor**. Either use a 24.04+ distro
> (`wsl --install -d Ubuntu-24.04`) or install a newer Python via deadsnakes. `suitectl`
> refuses to run on <3.11 rather than half-working.

Clone and install:

```bash
cd ~/code
git clone <your-fork-url> agent_observatory
cd agent_observatory
python3 suitectl.py install        # builds the component venvs + fetches assets
python3 suitectl.py doctor         # read this before starting — see §4
python3 suitectl.py start
```

Then — **in your Windows browser**, not inside Linux — open:

```
http://localhost:8131
```

That is the product surface. WSL2 forwards `localhost` from Windows into the VM
automatically: `.wslconfig`'s `localhostForwarding` defaults to `true`, so this needs no
configuration (Microsoft's WSL config documentation, synthesis §2.3, TRIANGULATED). No X
server, no VcXsrv, no WSLg, no desktop-in-Linux.

Stop the suite with:

```bash
python3 suitectl.py stop
```

---

## 4. Honesty: what is actually proven

**Every capability label on this platform comes from `doctor`. Read it, don't trust this
page.** Under WSL2, `python3 suitectl.py doctor` ends with a block like:

```
host: linux (WSL2 on Windows — kernel 5.15.167.4-microsoft-standard-WSL2)
...
windows/wsl2 capability truth:
  core web + ptyd        expected-ok-untested   (flips only when W2 passes)
  crew jail (bwrap)      expected-ok-untested   (W2 runs the arena's real bwrap_argv)
  voice (kokoro CPU)     expected-ok-untested
  gpu tiers (CUDA)       expected-ok-untested   (CUDA-in-WSL2: source-backed, unproven here)
  desktop launchers      unsupported: WSL has no Linux desktop — use the Windows browser
```

The three labels mean exactly this (there is
never one suite-wide "supported" flag):

| Label | Meaning |
|---|---|
| `supported` | Someone ran it on this platform and it worked. |
| `expected-ok-untested` | Source-backed reasoning says it should hold, **and no one has run it here**. Believe it at your own risk. |
| `unsupported: <reason>` | Known not to work, with the reason attached. Refused loudly, never degraded silently. |

Specifically, today:

* **The jail and the voice/GPU tiers show `expected-ok-untested`.** WSL2 does run
  `bubblewrap` — OpenAI ships bwrap sandboxing as its supported WSL2 path, which a vendor
  could not do if unprivileged user namespaces were broken there (synthesis §2.3,
  TRIANGULATED). But *namespaces working* is not *this suite's `bwrap_argv()` working*: the
  arena adds `--unshare-net` + a network namespace + `socat` bridging + a synthetic
  `/etc/passwd` + custom `/proc` mounts, and none of that has been run under WSL2. There is
  also known friction with **cgroup v2 delegation**: without `.wslconfig`
  `kernelCommandLine=cgroup_no_v1=all systemd.unified_cgroup_hierarchy=1` plus systemd
  delegation units, a non-root user gets only `memory` and `pids`, so the arena's `CPUQuota=`
  silently does less than it claims (SINGLE-SOURCED, synthesis §2.3/§4 item 4).
* **These rows flip only when the W2 hardware gate passes** — a real run on real hardware
  that either turns them `supported` or records an honest `unsupported: <reason>`. Nothing on
  this page can flip them.
* **WSL1 is `unsupported`, and refused.** `doctor` says so loudly and exits non-zero. It is
  never quietly downgraded into a partly-working install.
* **Desktop launchers are `unsupported` and always will be here.** WSL has no Linux desktop
  session; there is nothing for an XDG `.desktop` entry to launch into. Use the Windows
  browser. This is not a gap awaiting a gate — it is the design.

---

## 5. Warning: VirtualBox cannot host WSL2

> **Do not "test" this path inside VirtualBox.**
>
> **VirtualBox cannot host WSL2 at all** — it does not provide nested Hyper-V, which WSL2's
> lightweight VM requires. What happens instead is worse than a clean failure: the guest
> **silently lands you on WSL1**, where the jail is *known* to fail. A VirtualBox "test" of
> this path therefore produces **false verdicts** — it looks like WSL, it reports Linux, and
> the thing it proves is not the thing you shipped.
>
> Use a **real Windows 11 host**, or **KVM with nested virtualization explicitly verified**
> before you trust a single result.
>
> *(Synthesis §2.6 and §6.5: all three researchers agreed unreservedly on this asymmetry —
> "a VirtualBox test of path B is worse than no test". For the eventual `supported` flip, KVM
> is honest for engineering and CI, but a real Windows host is required.)*

---

## 6. Troubleshooting

### `wsl -l -v` shows VERSION 1

You are on WSL1. The jail and file-watching are known-broken there — `doctor` refuses. Fix:

```powershell
wsl --set-version <distro> 2
```

If that fails, enable the Virtual Machine Platform feature ([§1](#if-you-already-have-wsl)),
reboot, and retry. Check that virtualization is on in your BIOS/UEFI, and that you are not
running inside VirtualBox ([§5](#5-warning-virtualbox-cannot-host-wsl2)).

### `localhost:8131` is not reachable from the Windows browser

1. Confirm the suite is actually up **inside WSL**: `python3 suitectl.py status`, then
   `curl -sS http://127.0.0.1:8131/api/health`. If that fails, it is not a networking
   problem — read `obs_suite.log`.
2. Confirm nothing on the Windows side is stealing the port, and that a VPN or third-party
   firewall is not intercepting loopback.
3. If NAT is misbehaving, Windows 11 22H2+ offers mirrored networking — put this in
   `C:\Users\<you>\.wslconfig` and run `wsl --shutdown`:

   ```ini
   [wsl2]
   networkingMode=mirrored
   ```

4. `wsl --shutdown` from PowerShell, then reopen the distro, resolves most stale-forwarding
   states.

### `doctor` warns that the checkout is on a Windows drive

On WSL, `doctor` checks the resolved checkout root and prints this immediately under the
`host:` line when it sits on a mounted Windows drive:

```
WARNING: this checkout is on a Windows drive (/mnt/c) — 9p I/O is slow and file-watching
is unreliable there, so crew worktrees and train stores can stall. Move it under ~ (ext4)
and re-run `suitectl repair`   (see docs/install-windows-wsl.md §2)
```

It is a **warning, not a capability verdict**: no capability row changes and `doctor` still
exits 0. It also appears in `doctor --json` under `host_flavor.warnings`. Move the checkout
— copying across the boundary is slow but one-time:

```bash
cp -a /mnt/c/path/to/agent_observatory ~/code/
cd ~/code/agent_observatory
python3 suitectl.py repair      # rebuilds venvs — they are not relocatable
```

Venvs record absolute paths, so `repair` is required after any move.

### Python is older than 3.11

`suitectl` exits with `requires Python >= 3.11`. Use a newer distro
(`wsl --install -d Ubuntu-24.04`) rather than patching around the floor — the config reader
needs stdlib `tomllib`.

### Reporting a problem

Attach the machine-readable report — it carries the kernel string, the WSL classification,
every capability label, and the resolved config provenance:

```bash
python3 suitectl.py doctor --json > doctor.json
```

Include `doctor.json` in the issue, plus what you expected and what happened. On WSL, the
`host_flavor` block in that JSON is the single most useful thing in the report: it tells us
whether you were on WSL2, WSL1, or a kernel we could not classify.

---

## See also

* `suite_control/platform/linux/wsl.py` — the detection this page describes, and the
  per-capability truth table `doctor` prints.
