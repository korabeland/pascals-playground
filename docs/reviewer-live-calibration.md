# Running the reviewer canary and a calibration night

Two commands run the live reviewer steps from the
[P4R contract](review-p4r.md#live-ollama-calibration). Lab runs them at night,
one reviewer model per job. The test suite never calls a real Ollama, model,
browser night or Nightshift queue. A fake Ollama server stands in for each of
those, so the commands have not yet run against a real Ollama.

## Cancellation canary

```sh
python3 -m playground reviewer-canary --model <exact model> --ollama-version <pin> \
  --approval-reference <captain approval text> --records <private dir> \
  --nightshift-checkout <dir> --nightshift-config <file>
```

The command works in this order:

1. It reads Ollama's version and refuses any version other than `--ollama-version`. It sends no model request in that case.
2. It passes the same night admission checks as a calibration night: Nightshift admission, captain activity, protected jobs, memory, power, sleep hold and the time left before 06:00.
3. It starts one real reviewer request through the existing adapter, in a worker process that owns its own process group.
4. It waits until Ollama lists the model as loaded (`/api/ps`), then two more seconds so the request is still running.
5. It kills the worker's process group. This is the same cancellation the supervisor uses.
6. It passes only if Ollama no longer lists the model within two seconds of the kill. Every request uses `keep_alive: 0`, so the model leaves the list when its work ends.

The command writes a private record to `<records>/reviewer-canary/<id>.json`
(mode 0600). The record holds the Ollama version, model, digest, timings, and
`passed` with a `reason`. The reasons are `release_proven`, `version_mismatch`,
`not_admitted`, `request_finished_before_cancel`, `inference_not_proven_stopped`,
`model_never_loaded` and `canary_error`. Exit status 0 means the canary passed.
The canary does not need browser configuration. It still uses the shared host
reader to measure memory for the launcher's complete owned process tree.

Limit: Ollama has no run-status endpoint. A model that unloads inside the
two-second window is the proof, and a generation that finished by itself in
that window would look the same. The command rules this out when the worker
reports a finished reply before the kill. It cannot rule out a request that
ends naturally inside the window. Lab should read the timings in the record
before trusting a first pass on a new Ollama version.

## One calibration night

```sh
python3 -m playground reviewer-calibrate --model <exact model> --ollama-version <pin> \
  --approval-reference <captain approval text> (--canary | --canary-record <file>) \
  --records <private dir> --nightshift-checkout <dir> --nightshift-config <file> \
  --browser-config <host.json>
```

- `--canary` runs the canary for this model first. Without a pass, the command sends no fixture request and exits with status 1.
- `--canary-record` reuses a passing record. The record must name the same model, digest and Ollama version as now. Any other record is refused.
- `--model` accepts only the two approved exact names. The 35B must be `qwen3.6-35b-a3b:latest`.
- The command builds a night rung 0 calibration attempt with no builder and `keep_alive: 0`, then runs it through the existing runner, guard and `Calibration` adapter. The canary record's hash is bound into the attempt's recorded settings.
- Inside the attempt worker, the real browser checker renders each of the six broken pages. The guard runs before each page. The supervisor keeps watching captain activity, protected jobs, memory and the 06:00 deadline throughout, and the reviewer then reads each page's checker result.

The attempt record in `<records>/attempts.sqlite3` holds the six fixture
results, each reviewer note, the checker's findings per fixture
(`calibration_observation`) and the automatic word-match screen. Lab's existing
`sign_off_calibration` step reads that database. The command also writes a
summary to `<records>/reviewer-calibration/<id>.json` and prints it. The
automatic screen is not a trust decision: lab confirms real catches (5 of 6 or
more) and signs off.

Exit status 0 means all six fixtures ran. It says nothing about the screen.

## Nightshift jobs

`examples/nightshift/reviewer-calibration-35b.toml` and
`examples/nightshift/reviewer-calibration-dflash2-27b.toml` each declare one
model, priority `playground` and `peak_gb = 30`. The P5 job also declares 30
GiB, and the Playground tenant refuses anything above 30. A 32 GiB figure for
the DFlash2 27B would be refused by that tenant, so both examples use 30.
Whether the 27B really fits under 30 GiB is for Nightshift admission and lab to
judge. The cap covers a canary (15 minutes) and a calibration night (60 minutes).

Each job runs the command through `/bin/zsh -lc`. The login shell must define:

| Variable | Meaning |
| --- | --- |
| `PLAYGROUND_REPO` | this repository's checkout |
| `PLAYGROUND_RECORDS` | private records directory outside the repository |
| `PLAYGROUND_NIGHTSHIFT_CHECKOUT` | Nightshift checkout (code only is imported) |
| `PLAYGROUND_NIGHTSHIFT_CONFIG` | Nightshift `nightshift.toml` |
| `PLAYGROUND_BROWSER_CONFIG` | approved browser host JSON; required for calibration only |

The examples pin Ollama `0.40.16`, the version installed when they were
written. Confirm the pin before submitting. Submit with
`python3 -m nightshift.submit <file> --config <nightshift.toml>`.

## What the host readings mean

No production host existed before these commands. `playground/live_host.py`
supplies one from macOS commands. The free-memory estimate adds free and
inactive pages. macOS already includes speculative pages in the free count, and
purgeable pages can overlap inactive pages, so neither is added again. Power
comes from `pmset -g batt`. The awake budget is the time to the next 06:00
Eastern, and it counts only while a system sleep hold (Nightshift's
`caffeinate`) shows in `pmset -g assertions`. A command that fails or cannot be
read gives a reading the existing guard refuses, so the night does not start.
