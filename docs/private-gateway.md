# The pilot arm's private Hermes gateway

Pascal's own Hermes gateway is shut down every night at 22:01 and restarted at
about 06:10. The pilot arms run in that window, so on 2026-12-10 every arm failed
on its first Hermes call with "connection refused". Each pilot arm now starts a
Hermes gateway of its own after Nightshift admits it, serves only the Runs API
from it, and stops it when the arm ends. Nothing under `~/.hermes`, no launchd
unit and no Pascal gateway is read, changed, paused or contacted.

## What the arm gets

| Part | How it is private |
| --- | --- |
| Hermes home | A new folder under the system temporary folder (`pg-...`), staged from the frozen Playground profile. The profile is named `playground`, so the client's `/p/playground` route still matches. Only the frozen `SOUL.md`, the one `playground-safety` skill and a config derived from the frozen profile are written. |
| Config | The frozen profile's model, provider and context length, the selected builder as the model, the local model server as the only provider, an empty tool list for the API server, no MCP servers, no memory, no fallback providers, and session-title generation off. Hermes otherwise sends a second, background chat request per run to name the session. In the full arm that request could reach Ollama after the arm unloaded the builder for the 9B reviewer, and load the builder again beside it. |
| Code | A copy of the installed Hermes Python code (`PLAYGROUND_HERMES_CHECKOUT`, about 47 MiB). Only regular files from the code folders and the top-level modules are copied, and no `.env*` file is ever copied, so the checkout's project `.env` cannot be loaded. The copy's SHA-256 is recorded in the attempt's applied settings, so the record names the exact code that ran. |
| Port and key | A free loopback port chosen per arm, never 8642, and a fresh random key. Hermes exits with status 78 when the port is taken; it does not pick another port, and the arm records a start error. |
| Environment | A fixed short list: its own `HOME`, `TMPDIR`, `XDG_*` folders, `HERMES_GATEWAY_LOCK_DIR`, an empty `HERMES_BUNDLED_SKILLS` folder, `GATEWAY_MULTIPLEX_PROFILES=0`. No inherited credentials, proxy settings or Hermes paths. The private lock folder keeps it out of Pascal's gateway ownership record. |
| Network | A macOS `sandbox-exec` profile lets the gateway bind its own port and connect only to the local model server (Ollama, or the stub in the daytime check). A connection to any other port, including 8642, is refused by the kernel. |
| Pascal's Hermes home | The same profile denies the gateway any read or write under the real `~/.hermes`, except the Hermes virtual environment and its Python runtime. The daytime check passes with this rule, so the gateway needs nothing from Pascal's home, including its `.env` and `auth.json`. |
| Platforms | After start, the gateway's own state file must list the Runs API as the only connected platform. Any other platform fails the start. |

The installed Hermes (its state file reports code version 0.21.4) ignores `GATEWAY_MULTIPLEX_PROFILES=0` ("retired and was
ignored") and always serves the default profile plus every profile in its home.
The private home holds only an empty default and `playground`, and the gateway
reports `served_profiles: ["default", "playground"]`. Requests under
`/p/playground` are checked against the key in the profile's own `.env`, which
the arm writes (mode 600) inside the private folder. The default profile gets a
different random key that no one holds.

The client's existing checks are unchanged. Before a run it still reads
capabilities, refuses any enabled toolset with tools, and requires exactly the
`playground-safety` skill.

## Lifecycle

1. `prepare` stages the folder and code copy. This happens before the attempt is
   bound and admitted, so the code hash is part of the approved record. Nothing
   is running yet.
2. After Nightshift admits the arm, `start` launches the gateway behind a small
   guard process and waits up to 60 seconds for authenticated answers to the
   client's first three calls. A refusal, an early exit or a timeout records
   `gateway_start_error` and makes no model request.
3. The arm runs as before. On every exit path the client first cancels any run it
   owns and waits for release, then the gateway is stopped.
4. `stop` tells the guard to reap the tree (SIGTERM, 5 seconds, then SIGKILL, and
   any descendant that left the process group), then checks that the port no
   longer accepts connections and that no process of the group remains, then
   deletes the folder, after copying the run status and log out of it (see
   [A failed run keeps its evidence](#a-failed-run-keeps-its-evidence)). The
   arm's summary records `gateway.released`, the reason, the code hash and
   memory readings. If release is not proven, the arm exits with status 1 even
   though its record closed.

The guard runs in its own session, outside the arm's process group, so
Nightshift's group kill on preemption does not take it down. This departs on
purpose from keeping every descendant in the job's group: the guard must outlive
the kill to finish the cleanup. It watches its
parent, an explicit stop message, the gateway's exit and a hard lease (the job's
50 minute cap). If the arm is killed with SIGKILL, SIGTERM or a group kill, even
while a forked worker still holds the guard's pipe open, the guard sees the arm
gone within a fraction of a second, reaps the gateway and removes the folder.
The tests kill a real arm in each of those ways and then check that the port is
closed, the gateway and guard processes are gone and the folder is deleted.

An arm killed from outside, including by Nightshift or a hard lease, is cleaned
up by the guard without exporting gateway evidence.

## A failed run keeps its evidence

The client reads a run's status with a 250 ms socket timeout. Hermes sets an
agent up synchronously when a run starts, so a healthy run can be too busy to
answer one read. A socket timeout on that read-only request is now read once
more for the same run id. The retry timeout is at most 250 ms and can be
shorter when less time remains. A second timeout, any non-completed terminal
status, an expired request deadline or a requested cancellation still fails the
run as before. Submission and stop calls are never retried, and no timeout
value changed.

If the request deadline expires after a status-read timeout, the attempt keeps
the first observed timeout as error evidence while retaining the
`request_timeout` outcome.

Failure text stays `Hermes run failed`, and the outcome classification does not
change. The attempt's `error` event now also carries, as extra evidence only:

| Field | Meaning |
| --- | --- |
| `cause_type`, `cause_message` | the client's underlying exception, for example `TimeoutError` / `timed out` |
| `hermes_run_status`, `hermes_run_error` | for a terminal Hermes failure, the status and error text Hermes returned, with this client's key removed |
| `hermes_run_id` | the run the failure belongs to |

Before `stop` deletes the private folder, and only after it has proven the port
closed and no process left, it copies two files into
`<records>/pilot-gateway/<attempt id>/` (folder mode 0700, files 0600):

- `gateway-run-status.json`: the rows for this arm's runs from Hermes's own
  `runs_idempotency.db` (run id, timestamps and the public status JSON). The
  scope, idempotency key and fingerprint columns are not copied. Fields named
  like a key, token, secret, password or credential are masked.
- `gateway.log`: the newest 256 KiB combined from Hermes's gateway log at
  `hermes/logs/gateway.log` and the Playground profile log at
  `hermes/profiles/playground/logs/gateway.log`. The client's key and any
  `Bearer` value or `API_SERVER_KEY` value are masked. The guard's console
  capture is kept separately inside the temporary folder for startup
  diagnostics and is not exported as the gateway log.

Nothing else is copied: not the profile's `.env`, not any config. A copy that
fails is noted under `gateway.evidence.errors` in the arm's summary
(`gateway.evidence.saved` lists what was kept) and never delays or skips the
folder removal. A gateway whose release is not proven keeps its folder as
before, with nothing copied. A missing status database is recorded as an export
error, while an existing database with no rows is exported as an empty list.
These fields are separate from the Nightshift
admission stop reason, which this change does not touch.

## The daytime first-call check

```sh
python3 -m playground check-pilot-first-run --arm solo
```

It needs `PLAYGROUND_PROFILE_SOURCE` and `PLAYGROUND_HERMES_CHECKOUT` (or the
`--profile-source` and `--hermes-checkout` options). It starts a loopback model
stub, starts the arm's private gateway pointed at the stub, runs the client's
preflight, submits one run through the normal payload and idempotency path,
waits for it, stops everything and prints:

```
PASS solo: private Runs API accepted one run (run_...) and finished against the model stub; port 8642 never contacted (client connected only to port(s) [...]); gateway stopped, port closed, no process left
memory: gateway process tree 3 processes, 267 MiB idle, 281 MiB peak during the run; admission cap 30720 MiB (30 GiB) for the builder model alone
hermes code copy: sha256 ...
```

A failure prints `FAIL solo: <stage>: <error>; ...` and exits 1, naming the stage
(`private gateway start`, `client preflight`, `run submission`, `run result`) and
saying whether the gateway was proven stopped. No model is loaded and Ollama is
not contacted. The command starts no `launchctl` process and touches no gateway
it did not start.

"No request reached port 8642" rests on two things. The check records every
address the client process tries to connect to, even refused ones, and fails if
8642 appears. The gateway process cannot connect anywhere except the stub: a test
runs the same kernel profile against a listening tripwire port and against 8642
and sees both refused. The check does not read Pascal's gateway log. The arm
argument names the output only; every arm sends the same kind of builder request.

## Memory

Measured on 2026-12-11 with the installed Hermes (`602e76a88b`, with its local
edits), the frozen profile fixture, the 27B builder identity and a loopback
stub. Memory is resident size from `ps` summed over the gateway's process tree,
sampled during idle and during runs.

| Reading | Result |
| --- | --- |
| Start to first authenticated answer | about 3 seconds; up to 7.5 on a slow start (eight starts) |
| Idle, two or three processes | 220 to 290 MiB |
| Peak during one stubbed run | 281 to 301 MiB |
| Peak over eight runs with 60 KB prompts and 8 KB replies | 262 MiB, with no growth (252 MiB after the eighth run) |
| Copy of the Hermes code | 47 MiB on disk, 0.75 seconds |

The gateway adds at most about 0.3 GiB (301 MiB seen), roughly 1% of the 30 GiB admission cap. The pilot
declares 30 GiB for the builder model alone, "the larger of the two models, since
only one is loaded at a time". That figure is a declared ceiling. Nothing in this
repository measures the 27B alone; the earlier combined reading of the 27B and
the 9B was about 42.2 GB of 48 GB. The gateway's 0.3 GiB is not inside the 30 GiB
declaration, so if the 27B really uses all 30 GiB the total would pass the cap by
about 0.3 GiB. The existing one-model and 30 GiB checks are unchanged. Whether to
declare the gateway's memory, or to rely on Nightshift's live readings, is a
decision for the captain.

## Limits

- No real model was used. The stub answers streamed and plain chat requests, so
  real generation, model residency and the memory of a long generation are
  unmeasured. Against the stub, Hermes sent exactly one chat request per run with
  no `num_ctx` or other load options. Whether Ollama reloads the builder for
  that request is unverified.
- The kernel profile confines connections and hides `~/.hermes`. The gateway
  still runs as the same user and can read the user's other files.
- The guard is the only holder of the lease. If the guard itself is killed with
  SIGKILL while the arm is alive, the gateway keeps running until the arm stops
  it or exits. Nothing in the current flow does this.
- The code copy is taken from the working tree of the installed checkout, which
  carries local edits. The recorded hash identifies exactly that code; a pin to a
  clean release needs the checkout itself to be one.
- Hermes seeds files such as `SOUL.md` and empty skill folders into the private
  default home on first start. They are deleted with the folder.
- The daytime variant that pauses Pascal's gateway is a separate decision and is
  not built here.
