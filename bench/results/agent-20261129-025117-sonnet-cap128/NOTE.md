Stopped by hand after 2 of 10 tasks.

With `STEPBACK_CACHE_CAP_MB=128`, the `venv` task stalled: Sonnet ran
`apt-get install -y python3-venv python3-full`, and `python3-full` pulls in a
large set of packages. Under `memory.high=128M` apt and dpkg sat in D state
(memory.events: high=157595) for more than 20 minutes. Without the cap, the same
task took 38 s in agent-20261128-082149-sonnet.

A fixed memory.high cap is therefore not safe as a default for a real agent.
