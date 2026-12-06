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
- **Command channel**: commands reach the guest over vsock (a virtual socket between host and VM). A small guest agent (`stepback/guest_agent.py`, installed into the rootfs by `scripts/setup.sh`) runs each command as a job and keeps its output in a file. That matters because Firecracker resets every vsock connection whenever it takes a snapshot: the host reconnects and asks for the job again, and the command keeps running. Old sessions, or a guest without the agent, use SSH.
- **Background follow-up**: a checkpoint has a short critical part (pause, snapshot, disk clone, resume) and a slower follow-up (build the step's memory file, measure it, flush). The MCP server runs the follow-up in a background thread while the agent thinks about its next move. The next checkpoint or rollback waits for it first. The CLI still does it inline, because the process exits right away.
- **Intra-step epochs** (optional, `--epoch-ms`): while a long command runs, stepback saves memory-only diffs at a fixed interval. When the command ends, only the pages changed since the last save are left, so the final pause is short. This is the epoch idea from Remus-style checkpointing, applied inside one agent step.
- **Pre-pause flush**: Firecracker always fsyncs the disk file while the VM is paused. stepback runs `fdatasync` on the disk file just before pausing, while the guest is still running, so the fsync during the pause has little left to do. Set `STEPBACK_PRE_FLUSH=0` to turn this off.
- **Page-cache cap** (optional, `--cache-cap N`): runs the command inside a guest cgroup with `memory.high = N MiB`. Heavy commands then keep reusing the same guest pages for their file cache, instead of spreading over the whole guest. That keeps the diff small (see "Making heavy steps cheaper" below).
- **Network marker**: an nftables counter, in its own table, records whether a step sent traffic out of the VM (traffic to the host, and vsock, is not counted). When you go back past such a step, stepback warns that whatever it did on remote systems was not undone. If the counter cannot be read, the step is treated as if it sent traffic.

## Requirements

- Linux with KVM, or Windows 11 + WSL2 with `/dev/kvm`
- root (for the tap device, loop mount, iptables and nftables)
- Python 3.10+ (standard library only) on the host, Python 3 in the guest (the Ubuntu rootfs has it), `curl`, `ssh`, `nft`

## Setup

```bash
# inside WSL / Linux, as root
bash scripts/setup.sh
```

This installs `xfsprogs` and `squashfs-tools` if they are missing. It downloads the latest Firecracker release and the Firecracker CI guest kernel and Ubuntu 24.04 rootfs. It also creates a 40 GB sparse XFS image with reflink enabled and mounts it at `/root/stepback-data/mnt`. You can change the location with `STEPBACK_DATA`.

The loop mount does not survive a WSL restart. To mount it again, run `mount -o loop /root/stepback-data/xfs.img /root/stepback-data/mnt`.

If you set things up before the guest agent existed, run `bash scripts/install-guest-agent.sh` once. Sessions started after that use vsock.

## Usage

```bash
./sb start                          # boot a VM (512 MiB, 2 vCPUs), save step 0 (--channel ssh to skip vsock)
./sb exec "pip install X"           # run a command, then save a step
./sb exec --epoch-ms 100 "make"     # same, with intra-step epochs
./sb exec --cache-cap 128 "apt-get install -y gcc"   # same, page cache capped at 128 MiB
./sb peek "cat /etc/hostname"       # run a command without saving a step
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

Set `STEPBACK_EPOCH_MS` or `STEPBACK_CACHE_CAP_MB` to turn on epochs or the page-cache cap for MCP calls. `STEPBACK_ASYNC=0` makes the MCP server finish each checkpoint before replying.

## Tests and benchmarks

```bash
python3 -m unittest discover -s tests     # no VM needed (diskstat needs the XFS mount)
python3 tests/mcp_e2e.py                   # MCP server against a real VM
python3 tests/vm_e2e.py                    # epochs over vsock, failed commands, background work, restore integrity
python3 bench/run_bench.py all             # scenarios, memsweep, growth, epochsweep, cachecap, heavysize, channel, restoremode, postrestore
python bench/agent_run.py                  # real agent on 10 tasks (Windows side, needs `claude`)
```

`agent_run.py` uses Sonnet by default; set `STEPBACK_AGENT_MODEL=haiku` to try another model. If it stops at a Claude usage limit, run the remaining task names again with `STEPBACK_AGENT_OUT=<that run's folder>` to add them to the same run.

Results are written to `bench/results/<timestamp>/`.

## Results

The numbers below come from one machine (16 threads, 15.5 GB RAM, WSL2), under nested virtualization and with XFS on a loop device. Read them as relative numbers, not as absolute performance.

Everything in this section and in "Making heavy steps cheaper" was measured with the SSH channel and with the follow-up work done inline. "Waiting less" below shows what vsock and background work changed.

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
- With the pre-pause flush (now the default), a second run of the same 10 tasks also passed 10/10, cost US$0.11 and took 17 steps. The heavy steps dirtied about the same amount of memory as before, but their pauses dropped from 504–785 ms to 209–402 ms (median 652 → 319 ms). p90 went from 672 to 330 ms, and the guest was paused for 0.7% of the wall time instead of 1.3% (`bench/results/agent-20261129-031505-sonnet/`). In that run the network counter was broken (the nftables chain was named `fwd`, which is an nft keyword), so every step shows egress as unknown. This is fixed, and `tests/mcp_e2e.py` now checks it.
- **Sonnet vs Haiku** on the current setup (vsock, background follow-up, pre-pause flush), same 10 tasks:

  | model | passed | cost | steps (per task) | rollbacks | pause p50 / p90 | guest paused |
  |---|---|---|---|---|---|---|
  | Sonnet | 10/10 | US$0.193 | 17 (1.7) | 1 | 20 / 498 ms | 0.9% of wall time |
  | Haiku | 10/10 | US$0.015 | 27 (2.7) | 1 | 33 / 748 ms | 1.5% of wall time |

  Haiku split the work into more, smaller commands. In the rollback task, for example, it installed packages in three steps where Sonnet used one, so Haiku had more heavy steps and more pause time overall. Both models used the rollback tool on their own in the rollback task and nowhere else. The Sonnet run stopped at a usage limit after 8 tasks; the last 2 ran after the limit reset (`bench/results/agent-20261207-024025-sonnet/`, `bench/results/agent-20261207-023336-haiku/`; `python bench/agent_compare.py <dir> <dir>` prints the comparison).
- In the rollback task, the agent installed pip and both packages and timed them. It then called `sandbox_goto` to return to the state before the install, wrote `answer.txt`, and told the user that the package downloads themselves could not be undone.

**Storage**: 100 small steps (append a line, rewrite a 4 KB file) used about 9.4 MB each. Total use after 100 steps was 1.46 GB, including the 512 MB full memory image of step 0.

## Making heavy steps cheaper

The real-agent run showed that a few heavy steps, mostly package installs, account for almost all the pause time. We tried three ideas on three heavy commands, each started from the same saved state in a 512 MiB guest: `apt-get install gcc`, a 300 MB `dd` write followed by `sync`, and `tar` over all of `/usr` (reads only).

**Dropping the guest's cache or reporting free pages does not help.** Firecracker writes every page that its dirty bitmap marks, and the bitmap is not cleared when the balloon device discards a page (`dump_dirty` and `discard_range` in `src/vmm/src/vstate/memory.rs`, v1.18.0). A page the guest has already freed is still saved, just as zeros. We read the code to confirm this and did not run an experiment.

**Capping the page cache with a guest cgroup** (`--cache-cap`). The dirty bitmap counts pages, not writes, so a command that keeps reusing a small set of pages leaves a small diff. Dirty memory per step:

| command | no cap | 256 MiB | 128 MiB | 64 MiB |
|---|---|---|---|---|
| `dd` 300 MB + `sync` | 330 MB | 276 MB | 145 MB | 78 MB |
| `tar` over `/usr` (read only) | 280 MB | 276 MB | 190 MB | 148 MB |
| `apt-get install gcc` | 380 MB | 372 MB | 230 MB | timed out |

Even reading files dirties guest memory, because the data is copied into the guest's page cache. At 64 MiB, apt and dpkg themselves ran out of room (`memory.high` also counts their own memory) and were throttled until the 900 s timeout.

**Pre-pause flush.** Capping alone barely shortened the pause: the `dd` step with a 64 MiB cap dirtied only 78 MB but still paused for about 300 ms. That pause was Firecracker's fsync of the disk file, which wrote out the 300 MB the guest had just written. Flushing the disk file from the host just before pausing moves that work out of the pause. Average of 2 runs:

| command | nothing | pre-flush only | cap only | cap + pre-flush |
|---|---|---|---|---|
| `dd` 300 MB + `sync` | 685 ms | 409 ms | 299 ms (64 MiB) | **55 ms** (64 MiB) |
| `apt-get install gcc` | 585 ms | 339 ms | 640 ms (128 MiB) | **261 ms** (128 MiB) |

Each fix only works well together with the other one: the cap shrinks the memory part of the pause, and the pre-flush removes the disk part. The pre-flush itself took 20–360 ms, but the guest keeps running during that time. Pre-flush is now on by default.

**The cap is not safe as a default for a real agent.** We re-ran the agent tasks with `--cache-cap 128`. In the `venv` task, Sonnet chose to install `python3-full`, which pulls in a large set of packages. Under the 128 MiB limit, apt and dpkg sat throttled for more than 20 minutes, while the same task took 38 s without the cap. You cannot know in advance what an agent will install, so the cap stays off by default. It is still useful for workloads you know, such as a build that streams large files.

**Guest size sets the ceiling.** Without a cap, `apt-get install gcc` dirtied 207 MB in a 256 MiB guest, 379 MB in 512 MiB and about 500 MB in 1 GiB, with pauses of about 0.3 s, 0.5–1.6 s and 2.5–2.7 s. A heavy step fills whatever page cache it can, so the worst pause grows with guest RAM.

Pause times on this machine are noisy. The same setup can pause for 225 ms in one run and 815 ms in the next, because host I/O from WSL gets in the way. The dirty-memory numbers repeat closely between runs.

Raw data: `bench/results/20261128-224247` (caps 256–64), `20261128-231825` (cap × pre-flush) and `20261128-232419` (guest size).

## Waiting less: vsock and background work

What does the agent actually wait for? For each step, it waits for the command's round trip plus the checkpoint. We ran 15 small steps (append a line to a file) with 1 s of "thinking" between them, and then 5 rollbacks, in a 512 MiB guest. Medians:

| setup | command round trip | checkpoint | agent waits per step | VM paused | dirty per step | rollback |
|---|---|---|---|---|---|---|
| SSH, inline (before) | 153 ms | 421 ms | 576 ms | 13.6 ms | 9.2 MB | 454 ms |
| vsock, inline | 10 ms | 389 ms | 399 ms | 11.3 ms | 5.0 MB | 175 ms |
| vsock, background | 10 ms | 17 ms | **27 ms** | 11.1 ms | 4.9 MB | 209 ms |

- vsock removes the SSH handshake: a command round trip drops from about 150 ms to about 10 ms. A rollback no longer waits about 330 ms for SSH to come back; the guest agent answers 60–100 ms after the snapshot loads.
- Background follow-up removes the memory-file build and the flush from the agent's wait. The agent now waits only for the pause itself plus the pre-pause flush.
- Without sshd, a small step dirties about 5 MB of guest memory instead of about 9 MB.

Two real-agent tasks (nginx, and the rollback task) also passed over vsock with background work (`bench/results/agent-20261201-024305-sonnet/`). The follow-up work was always done before the agent's next command arrived, so the next checkpoint never had to wait for it.

Raw data: `bench/results/20261201-024128`.

**Faster rollback.** A rollback used to re-run the host network setup (`ip`, `iptables`, `nft`) every time, about 37 ms. It now skips that when the tap device is already up, and re-checks it in the background. With vsock, a rollback now takes about 140 ms (`bench/results/20261207-023133`). Median breakdown over 8 rollbacks: stopping the old Firecracker process 41 ms, cloning the disk 4 ms, starting Firecracker 7 ms, loading the snapshot 15 ms, waiting for the guest agent to answer 50–70 ms. The guest usually answers the very first connection attempt, but that attempt alone takes about 45 ms. The next section checks why.

## Rollback page faults (experimental userfaultfd restore)

**What the wait is.** Between loading the snapshot and the guest agent's first answer, the Firecracker process took about 1,200 page faults, and the wait was 74–106 ms. That is 60–90 µs per fault, about fifty times slower than an ordinary minor fault. Dropping the memory file from the host page cache first made no difference, so the cost is not disk reads. To find out whether the time goes to host page faults or to building the nested-virtualization page tables (EPT), we restored through Firecracker's userfaultfd ("Uffd") backend, with our own page server (`stepback/uffd_handler.py`) filling guest memory before the VM resumes. With all 512 MB copied in first, the guest answered 8 ms after resuming, against about 45 ms with the normal file mapping. So the host page faults are the cost.

**REAP-style working set.** Copying everything first takes 200–350 ms, which is worse than the faults it saves. Like REAP, the page server records which pages the guest touches between resuming and answering, about 1,850 pages, and copies only those before the next resume, which takes about 9 ms. Two details mattered:

- Python start-up (~50 ms) has to stay out of the rollback, so a page server is started ahead of time and only told which step to serve once Firecracker connects.
- After the working set, the page server must not bulk-copy the rest of memory. A fully populated 512 MB anonymous mapping made stopping that VM at the next rollback about 20 ms slower. In `uffd-lazy` mode it serves the remaining pages on demand for the VM's lifetime. It copies a 256 KB block around each fault, because one Python round trip per 4 KB page (about 130 µs) made a later 64 MB read take 2.2 s instead of 0.25 s.

Rollback, median of 8, every restore checked (page-cache data intact, no kernel BUG/Oops, and a step taken afterwards restores correctly):

| restore mode | stop old VM | load (incl. prefetch) | guest answers | rollback total |
|---|---|---|---|---|
| file mapping (default) | 47 ms | 12 ms | 47 ms | 117 ms |
| uffd, copy everything first | 85 ms | 351 ms | 8 ms | 438 ms |
| uffd, working set + background fill | 72 ms | 14 ms | 9 ms | 109 ms |
| uffd, working set + on demand (`uffd-lazy`) | 51 ms | 14 ms | 11 ms | **91 ms** |

Hashing a 64 MB file that only lived in the guest page cache right after a rollback took 247 ms with the file mapping and 258 ms with `uffd-lazy`.

`uffd-lazy` makes a rollback about 22% faster, but the file mapping stays the default. The lazy page server is an extra Python process that has to stay alive as long as the VM: if it dies, the guest hangs on its next missing page. Turn it on with `STEPBACK_RESTORE=uffd-lazy`. `tests/vm_e2e.py` passes in both modes. Raw data: `bench/results/20261207-063010` (restore modes) and `bench/results/20261207-063140` (rollback, then 64 MB).

All of this was measured under WSL2 nested virtualization, where each first touch is unusually expensive. On bare metal the file mapping's faults should be much cheaper, so the gap is likely smaller. We have not measured that.

## What we learned

1. **The pause depends on how much memory a step changes, not on the size of the VM.** A small command pauses the guest for 13–15 ms whether the guest has 256 MB or 2 GB.
2. **At the VM level, no step is "clean".** Even `true` changes about 9 MB of guest memory over SSH, from sshd forking, process setup and kernel activity, and about 5 MB over vsock. Skipping checkpoints when nothing changed, which works at the process level (see Crab below), does not apply to whole-VM memory.
3. **Disk changes show up late.** The guest keeps writes in its page cache, so a step's disk delta often appears a few steps later, or only after `sync`. This does not break consistency, because the page cache is in the memory snapshot. It does mean per-step disk numbers are misleading unless the guest flushes.
4. **Epochs move the pause off the end of the command.** With a 100–200 ms interval, the pause after a heavy command drops from about 540 ms to about 11 ms. The longest single pause drops to about 90–120 ms. The cost is more total pause time and a slower command, because pages that are written again get copied again. This is the classic epoch-length trade-off.
5. **Two storage traps.** First, Firecracker always fsyncs the disk file during a snapshot. On a loop-mounted XFS, that fsync flushes every dirty page of the whole image file, so pauses grew from 9 ms to 180 ms until stepback started flushing after each step. Second, XFS by default reserves 128 KB of copy-on-write space for each scattered 4 KB write. That made each step cost about 46 MB instead of 9 MB, until stepback set `cowextsize` to 4 KB.
6. **Restore was dominated by reconnecting.** Loading the snapshot takes 11–15 ms. Over SSH, the other ~400 ms was spawning Firecracker and waiting for SSH. With vsock and without re-running the network setup, a rollback takes about 140 ms. Most of that is the old Firecracker process exiting (about 40 ms) and the restored guest answering for the first time (about 50 ms).
7. **A real agent takes few, large steps.** Sonnet often installs, configures and tests in a single command. With one checkpoint per command, undo cannot go back to a point inside such a step.
8. **Heavy steps are mostly guest page cache, plus the disk fsync.** Dropping the cache after the fact does not help, because Firecracker still saves every page that was dirty. Capping the page cache with a guest cgroup keeps the dirty set small. A host flush just before the pause takes the disk fsync out of the pause. Together they cut a 300 MB write from 685 ms to 55 ms of pause, and an apt install from 585 ms to 261 ms.
9. **A lost diff silently corrupts a step.** Every diff snapshot clears Firecracker's dirty bitmap. In one test, a command failed after several epoch diffs had been taken, and those diffs were never applied anywhere. The next step's memory was then a mix of old and new pages. Restoring it made the guest kernel panic inside the vsock driver. Nothing on the host side noticed anything wrong. Unapplied diffs are now recorded in the session state, and the next checkpoint must apply all of them, even when the command fails. `tests/vm_e2e.py` covers this case, and when we put the old behaviour back on purpose, the test failed.
10. **After a rollback, the wait is page faults, and a working set fixes most of it.** About 1,200 first-touch faults cost about 45 ms before the guest can answer. Copying the ~1,850 pages the guest needs at that moment before resuming (REAP's idea) brings it to about 10 ms. The details decide whether it pays off: keep the page server's start-up out of the rollback, and don't populate memory that will only make the next VM teardown slower.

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
- One VM at a time.
- `STEPBACK_RESTORE=uffd-lazy` is experimental: the guest depends on a Python page server for its whole life.
- The guest agent runs any command it is sent, as root, with no authentication. Anything on the host that can open the session's `v.sock` can run commands in the guest.
- Firecracker's incremental (diff) snapshots are still a developer preview upstream.
- The numbers come from WSL2 nested virtualization with XFS on a loop device. They have not been checked on bare-metal Linux.
- Old steps are never garbage-collected.
- `--cache-cap` limits all of the command's memory, not only its file cache. Set it too low and memory-hungry commands crawl (apt with 64 MiB never finished).
