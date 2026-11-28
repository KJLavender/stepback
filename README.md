# stepback

**English** | [繁體中文](README.zh-TW.md)

stepback gives an AI agent's sandbox an undo button. The agent runs shell commands inside a Firecracker microVM (a small, fast virtual machine). After every command, stepback saves the VM's memory and disk. If the agent breaks something, you can go back to any earlier step. Files, installed packages and running processes all come back.

It is also a measurement tool. It records how long the VM is paused for each save, how much memory each command changes (its "dirty pages"), and how much disk space the history uses. That data is the main point of the project.

Status: research prototype. Tested only on Windows 11 + WSL2 (Ubuntu 26.04, kernel 6.18) with Firecracker v1.18.0.

## How it works

- **Memory**: step 0 is a full Firecracker snapshot. Every later step is a *diff* snapshot, meaning only the memory pages written since the previous step (Firecracker reads KVM's dirty page log). After the VM resumes, stepback builds a complete memory file for the step. It clones the parent's memory file with a reflink (a copy that shares blocks until one side is written) and applies the diff with `snapshot-editor`. Going back to any step therefore loads one file. Restore time does not grow with the number of steps.
- **Disk**: the VM's disk image lives on XFS. At each step, stepback clones it with a reflink, which takes about 3–5 ms whatever the image size.
- **Consistency**: memory and disk are saved during the same pause. Data the guest has not written to disk yet is still in guest memory, so it is in the memory snapshot. No sync inside the guest is needed.
- **Steps form a tree**. If you go back to step 3 and run something new, you start a new branch, and the old steps 4 and 5 are kept.
- **Intra-step epochs** (optional, `--epoch-ms`): while a long command runs, stepback saves memory-only diffs at a fixed interval. When the command ends, only the pages changed since the last save are left, so the final pause is short. This is the epoch idea from Remus-style checkpointing, applied inside one agent step.
- **Network marker**: an iptables counter records whether a step sent traffic out of the VM (SSH to the host is not counted). When you go back past such a step, stepback warns that whatever it did on remote systems was not undone.

## Requirements

- Linux with KVM, or Windows 11 + WSL2 with `/dev/kvm`
- root (for the tap device, loop mount and iptables)
- Python 3.10+ (standard library only), `curl`, `ssh`

## Setup

```bash
# inside WSL / Linux, as root
bash scripts/setup.sh
```

This installs `xfsprogs` and `squashfs-tools` if they are missing. It downloads the latest Firecracker release and the Firecracker CI guest kernel and Ubuntu 24.04 rootfs. It also creates a 40 GB sparse XFS image with reflink enabled and mounts it at `/root/stepback-data/mnt`. You can change the location with `STEPBACK_DATA`.

The loop mount does not survive a WSL restart. To mount it again, run `mount -o loop /root/stepback-data/xfs.img /root/stepback-data/mnt`.

## Usage

```bash
./sb start                          # boot a VM (512 MiB, 2 vCPUs), save step 0
./sb exec "pip install X"           # run a command, then save a step
./sb exec --epoch-ms 100 "make"     # same, with intra-step epochs
./sb log                            # list steps, pause times, dirty memory, disk changes
./sb undo                           # go back to the parent of the current step
./sb goto 3                         # go back to the state right after step 3
./sb stop                           # kill the VM, keep the steps
./sb destroy                        # kill the VM and delete everything
```

Only one VM can run at a time, because all sessions share the same tap device and guest IP.

## Use it from an agent (MCP)

`./sb mcp` runs an MCP server on stdio with four tools: `sandbox_exec`, `sandbox_undo`, `sandbox_goto` and `sandbox_log`. When the agent goes back, the tool reply lists the commands that are no longer in effect. It also warns about steps that talked to the network, so the agent's view matches the sandbox.

Example for Claude Code on Windows:

```bash
claude mcp add stepback -- wsl -u root -e /mnt/c/<path-to-repo>/sb mcp
```

Set `STEPBACK_EPOCH_MS` to turn on epochs for MCP calls.

## Tests and benchmarks

```bash
python3 -m unittest discover -s tests     # no VM needed (diskstat needs the XFS mount)
python3 tests/mcp_e2e.py                   # MCP server against a real VM
python3 bench/run_bench.py all             # scenarios, memsweep, growth, epochsweep
python bench/agent_run.py                  # real agent on 10 tasks (Windows side, needs `claude`)
```

`agent_run.py` uses Sonnet by default; set `STEPBACK_AGENT_MODEL=haiku` to try another model.

Results are written to `bench/results/<timestamp>/`.

## Results

The numbers below come from one machine (16 threads, 15.5 GB RAM, WSL2), under nested virtualization and with XFS on a loop device. Read them as relative numbers, not as absolute performance.

**Damaging commands, then going back.** All four scenarios passed:

| scenario | what it did | memory changed | VM paused | going back |
|---|---|---|---|---|
| package install | `apt-get install python3-pip` + `pip install rich` | 471 MB + 131 MB | 979 ms + 173 ms | pip and rich gone |
| delete project | `rm -rf` on 200 files | 11 MB | 14 ms | checksums match |
| break /etc | edit `/etc/passwd` so root cannot log in over SSH | 10 MB | 29 ms | SSH works, files match |
| big write | `dd` 300 MB + `sync` | 327 MB | 894 ms | file gone |

**Pause per step vs guest memory size** (10 `true` commands, median):

| guest memory | step 0 full snapshot | pause per step | dirty per step | load snapshot | restore incl. SSH reconnect |
|---|---|---|---|---|---|
| 256 MB | 206 ms | 13.0 ms | 8.9 MB | 11 ms | 416 ms |
| 512 MB | 468 ms | 13.3 ms | 9.0 MB | 12 ms | 403 ms |
| 1 GB | 1798 ms | 14.5 ms | 9.0 MB | 15 ms | 441 ms |
| 2 GB | 4538 ms | 15.1 ms | 9.0 MB | 13 ms | 424 ms |

**Intra-step epochs** (writing 300 MB with `dd`, 1 GB guest, median of 3):

| epoch | final pause | longest pause | total paused | command time |
|---|---|---|---|---|
| off | 538 ms | 538 ms | 538 ms | 1.6 s |
| 50 ms | 13 ms | 95 ms | 878 ms | 2.8 s |
| 100 ms | 11 ms | 92 ms | 580 ms | 2.4 s |
| 200 ms | 12 ms | 123 ms | 521 ms | 2.3 s |
| 500 ms | 36 ms | 200 ms | 454 ms | 2.2 s |

**A real agent.** `bench/agent_run.py` gives Claude Code in print mode (`claude -p`, model Sonnet) only the four sandbox tools, then runs 10 everyday tasks. The tasks are: write a script, set up nginx, make a virtualenv, create a SQLite database, fix a bug, analyze a log, clean up files, install gcc, set up a cron job, and one task that asks the agent to leave the system as it found it. It uses your Claude Code login, not an API key. Results are in `bench/results/agent-20261128-082149-sonnet/`; `python bench/agent_report.py <dir>` prints the summary.

- All 10 tasks passed, for a total of US$0.14. The agent took only 16 steps, because Sonnet did most tasks in one or two large commands.
- Pause per step: median 33 ms, p90 672 ms, max 785 ms. The pauses split into two groups. Steps that install packages with apt dirty 320–470 MB of the 512 MB guest, because the guest page cache fills up with downloaded packages. The other steps dirty 11–28 MB.
- Pause ≈ 7.6 ms + 1.5 ms for each MiB of dirty memory (r = 0.97).
- No step had zero dirty memory. 5 of the 16 steps (31%) sent traffic out of the VM.
- Over the whole run, the guest was paused for 1.3% of the agent's wall time. Building memory files and flushing after resume took another 3.2%. That work currently delays the tool reply, but it could run in the background.
- In the rollback task, the agent installed pip and both packages and timed them. It then called `sandbox_goto` to return to the state before the install, wrote `answer.txt`, and told the user that the package downloads themselves could not be undone.

**Storage**: 100 small steps (append a line, rewrite a 4 KB file) used about 9.4 MB each. Total use after 100 steps was 1.46 GB, including the 512 MB full memory image of step 0.

## What we learned

1. **The pause depends on how much memory a step changes, not on the size of the VM.** A small command pauses the guest for 13–15 ms whether the guest has 256 MB or 2 GB.
2. **At the VM level, no step is "clean".** Even `true` changes about 9 MB of guest memory, from sshd forking, process setup and kernel activity. Skipping checkpoints when nothing changed, which works at the process level (see Crab below), does not apply to whole-VM memory.
3. **Disk changes show up late.** The guest keeps writes in its page cache, so a step's disk delta often appears a few steps later, or only after `sync`. This does not break consistency, because the page cache is in the memory snapshot. It does mean per-step disk numbers are misleading unless the guest flushes.
4. **Epochs move the pause off the end of the command.** With a 100–200 ms interval, the pause after a heavy command drops from about 540 ms to about 11 ms. The longest single pause drops to about 90–120 ms. The cost is more total pause time and a slower command, because pages that are written again get copied again. This is the classic epoch-length trade-off.
5. **Two storage traps.** First, Firecracker always fsyncs the disk file during a snapshot. On a loop-mounted XFS, that fsync flushes every dirty page of the whole image file, so pauses grew from 9 ms to 180 ms until stepback started flushing after each step. Second, XFS by default reserves 128 KB of copy-on-write space for each scattered 4 KB write. That made each step cost about 46 MB instead of 9 MB, until stepback set `cowextsize` to 4 KB.
6. **Restore is dominated by reconnecting.** Loading the snapshot takes 11–15 ms. The other ~400 ms is spawning Firecracker and waiting for SSH. A vsock channel would cut most of that.
7. **A real agent takes few, large steps.** Sonnet often installs, configures and tests in a single command. With one checkpoint per command, undo cannot go back to a point inside such a step.
8. **Heavy steps are mostly guest page cache.** Package installs fill the guest's page cache, and those pages count as dirty even though the data is also on disk. Two ideas to test next: drop the guest's clean page cache before a checkpoint, or have the guest report free pages to the host.

## Related work

Other people work on the same problem. If you want the fastest checkpoints, look at these first:

- [DeltaBox](https://arxiv.org/abs/2605.22781): Firecracker + XFS reflink + a modified overlayfs + CRIU inside the guest. It reports a 10.8 ms checkpoint and a 1.9 ms restore. It also measured a "Firecracker diff snapshot + device-mapper" baseline at 622 ms / 3.4 s (different hardware from ours).
- [CubeSandbox](https://github.com/TencentCloud/CubeSandbox): open-source sandbox with snapshot, clone and rollback built on FICLONE (reflink).
- [Crab](https://arxiv.org/abs/2604.28138): decides per agent turn whether a checkpoint is needed, and finds that over 75% of turns change no state that needs recovery.
- [Planarian](https://arxiv.org/abs/2609.35366): adds compensating actions so remote (MCP) state can be undone too.
- [AgentRewind](https://arxiv.org/abs/2608.14380): rewinds workspace files and the agent's context, and keeps a summary of the failed attempt.
- [Safe to Resume?](https://arxiv.org/abs/2608.29381): shows how a correct rollback can still be unsafe, for example a double payment or a stale validation result.

stepback restores the whole VM with plain Firecracker snapshots, and it measures what that costs per agent step.

## Limitations

- Network effects are only flagged, not undone.
- One VM at a time, and the commands go over SSH.
- Firecracker's incremental (diff) snapshots are still a developer preview upstream.
- The numbers come from WSL2 nested virtualization with XFS on a loop device. They have not been checked on bare-metal Linux.
- Old steps are never garbage-collected.
