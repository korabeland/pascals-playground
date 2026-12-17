# Diagnostician pilot

The pilot asks one question: does a 9B model's short diagnosis help the 27B
builder repair a page whose first draft failed the checker? It is untrained:
no adapter is built or loaded. It runs on the [P4R review loop](review-p4r.md)
and the [P5 Hermes builder route](p5-live.md), as rung 0 night work that is
never scored against the rung ladder. A 2026-12-15 live rehearsal exercised the
`full` and `single` arms, but neither completed: `full` crashed during an early
refusal, and `single` stopped on swap growth during its first builder load. The
runner changes address both failures; a live rerun remains pending.

## Arms

Each task runs three arms, one attempt each, with the same caps.

| Arm | Rounds | Before its one repair round, the builder gets |
| --- | --- | --- |
| `single` | 1 | no repair round: the first draft is checked once |
| `solo` | 2 | the checker's failed checks and findings |
| `full` | 2 | the 9B reviewer's `DIAGNOSIS` and `NEXT STEP` note |

Every arm has a 40-minute shared clock, 9 requests (the builder may take up to
four steps per round), 200 tool calls, 900 seconds per request and the frozen
profile's reply cap. Each arm records its own seed, so the three arms never
send the same opening builder request. A round with a failed check after the
last allowed round ends the attempt with the reason `round_limit`.

The reviewer is accepted only as the exact installed name
`qwen3.5:9b-nvfp4-64k` and the digest Ollama reports for it. The existing
identity checks resolve that pair before admission and recheck it around every
request. It is a separate reviewer identity, accepted only in pilot full
arms: calibration nights and the open-ended review loop still refuse it. It has
no calibration sign-off, so it never receives screenshots. Its note still
reaches the builder, because the captain approved this arm. Pilot attempts
therefore never switch to the solo fallback that an unsigned open-ended full
arm uses.

## One model at a time

The memory check found that the 27B builder and the 9B reviewer, both with
long prompts, peaked at about 42.2 GB of 48 GB. The lowest free memory was 12%
and swap grew by 3.8 GB. That is not safe headroom, so the full arm swaps them
each round.

Before every builder request in all three arms, the pilot checks that Ollama
does not have the 9B reviewer loaded. If needed, it unloads the reviewer and
confirms its absence before dispatching the builder request. This requires the
local Ollama endpoint even for `single` and `solo`; those arms still send no
reviewer request. Each check's elapsed time is recorded as a
`reviewer_residency` event and included in `swap_seconds`.

Around each reviewer request in the `full` arm:

1. Ollama's loaded-model list (`/api/ps`) must show the builder. Hermes serves
   it through this Ollama; if Ollama does not hold it, the builder may be
   loaded somewhere else, and the attempt stops.
2. The builder is unloaded with an empty generate request and `keep_alive: 0`.
   Its absence from the list is confirmed.
3. The reviewer request runs with `keep_alive: 0`. Its absence is confirmed
   afterwards, even when the request timed out or its note was dropped.
4. The builder is loaded again with an empty generate request, and its
   presence is confirmed before the repair round starts.

Unload waits are limited to 60 seconds and the reload to 240 seconds. No wait
may run past the time the arm has left. All of it runs on the arm's shared
clock. The round entry's `swap` section records `builder_unload_seconds`,
`reviewer_unload_seconds`, `builder_reload_seconds` and `total_seconds`.

A step that cannot be confirmed ends the attempt as a setup failure. It never
goes on with both models possibly loaded. Failure to confirm reviewer absence
before a builder request also ends the attempt as a setup failure. The reasons
are `builder_residency_unproven`, `reviewer_residency_unproven`,
`builder_unload_unconfirmed`, `builder_unload_failed`,
`reviewer_unload_unconfirmed`, `reviewer_unload_failed` and
`builder_reload_failed`.

The swap pulls nothing and changes no Ollama setting. A captain arrival or
another hard stop during the reviewer request ends the attempt without
reloading the builder.

## Night rules

A night holds either one P5 attempt or the three arms of one pilot task. It
never holds both, and never arms from two pilot tasks. Three 40-minute arms use
the same 120 minutes of live builder time as one P5 attempt. The limit of three
attempts per night still applies. A second attempt of one arm on one task in
one night is refused, as is an arm without a seed or with a reused seed.

The parent supervisor keeps captain activity, protected jobs, memory and the
06:00 deadline under watch while the worker waits on Ollama. The live tenant's
priority reading runs Nightshift's readers, which can take longer than the
supervisor's 0.1-second observation limit. So for pilot attempts a parent
thread keeps the newest priority and memory readings. The guard still refuses
any reading older than five seconds, and a failed read leaves no reading.

During a live pilot's first builder request, the runner permits swap growth if
the builder was absent when the attempt started. The exception ends at the
first reply. Admission checks and later swap-growth checks remain active.

## Queueing the jobs

```sh
/opt/homebrew/Caskroom/miniforge/base/bin/python3 -m playground pilot-jobs \
  --brief-file <private brief file> --task <short name> \
  --approval-reference '<captain approval text>' --ollama-version <pin> \
  --records <private records dir> [--env-file <settings file>] \
  [--submit --nightshift-checkout <dir> --nightshift-config <nightshift.toml>]
```

The command copies the brief to `<records>/pilot-tasks/<sha256>.txt` and writes
three job files to `<records>/pilot-jobs/`, all readable only by their owner.
It prints each job and its seed. With `--submit`, it passes each file to
`python3 -m nightshift.submit <file> --config <nightshift.toml>`, which
validates it against Nightshift's own rules from the Nightshift checkout. The
queueing shell must resolve `python3` on `PATH` to Python 3.11 or newer.
Without `--submit`, from the Nightshift checkout submit each printed file with
a compatible interpreter, for example:
`/opt/homebrew/Caskroom/miniforge/base/bin/python3 -m nightshift.submit <file> --config <nightshift.toml>`.

Each job runs the absolute path reported by Python when it starts `pilot-jobs`:
`<python executable> -m playground pilot-arm`. The command checks that this
reported path is absolute and executable. It runs that path with `-c` and
requires it to report Python 3.11 or newer. This version provides `tomllib`,
which Nightshift needs. Its declared values:

| Field | Value |
| --- | --- |
| `duration_cap_min` | 50: the arm's 40 minutes plus setup, browser preflight and cleanup |
| `estimate_min` | 40 |
| `peak_gb` | 30, the larger of the two models, since only one is loaded at a time |
| `models` | the 27B; the full arm also names the 9B |
| `priority` | `playground`, with `on_preempt = "kill-safe"` |

Each job runs through `/bin/zsh -lc`. Without `--env-file`, the login shell
must define the seven settings below. With `--env-file`, the job reads them
from that one file instead, so it works with an empty login environment. The
login shell is not touched.

The settings are:

| Variable | Meaning |
| --- | --- |
| `PLAYGROUND_REPO` | this repository's checkout |
| `PLAYGROUND_RECORDS` | private records directory outside the repository |
| `PLAYGROUND_NIGHTSHIFT_CHECKOUT` | Nightshift checkout (code only is imported) |
| `PLAYGROUND_NIGHTSHIFT_CONFIG` | Nightshift `nightshift.toml` |
| `PLAYGROUND_BROWSER_CONFIG` | approved browser host JSON |
| `PLAYGROUND_PROFILE_SOURCE` | the frozen Playground profile folder that P5 uses; each attempt stages a new private copy |
| `PLAYGROUND_HERMES_CHECKOUT` | the installed Hermes checkout (with its `venv`); each arm starts its own private gateway from a credential-free copy of its code, see [private-gateway.md](private-gateway.md) |

### The settings file

`pilot-jobs --env-file <path>` names a plain file such as
`~/.config/playground/env`. It holds `KEY=VALUE` lines for the seven names
above, plus comments (`#`) and blank lines. Values are literal text: no quotes,
no `$` expansion. Paths must be absolute. It holds no secret; each arm makes
its own Hermes key.

The command refuses the file, with a message that names it, unless it:

- exists and is a regular file, not a symbolic link;
- is owned by the current user;
- is not writable by group or others;
- has only the seven names, each at most once, and no other kind of line.

The job stores the file's absolute path. Before it changes into
`$PLAYGROUND_REPO`, the job's shell reads the file line by line. It exports a
line only if it starts with one of the seven names, and it never evaluates the
text. The job stops if the file is gone or `PLAYGROUND_REPO` is unset. The
file is read again each night, so later edits apply to jobs already queued; the
shell loader still accepts only the seven names.

The generated job shell loads these settings before starting `pilot-arm`. The
arm command uses its explicit flags first, then the `PLAYGROUND_` environment.
With or without `--env-file`, each job uses the exact path returned by
`sys.executable` after the selector checks that the path is absolute and
executable and runs Python 3.11 or newer. On macOS, `PYTHONEXECUTABLE` can
change the path Python reports. The option only changes how settings are
loaded.

The command never reads the live Hermes home, its `.env` file or a credential
store. The arm's private gateway runs from a copy of the Hermes code that holds
no `.env` file.

Each arm writes a short summary to `<records>/pilot/<attempt id>.json` and
prints it. Exit status 0 means the attempt ran to a closed record. It says
nothing about whether the page passed.

## Results

`python3 -m playground score --records <private records dir>` adds a `pilot`
list. Each entry is one builder, reviewer, checker and skill set, across tasks,
with one block per arm:

| Field | Meaning |
| --- | --- |
| `first_repair_pass_rate` | of the decided attempts whose first draft reached the checker and failed, the share that passed after one repair round |
| `repair_attempts`, `first_repair_passes` | that rate's denominator and numerator |
| `first_draft_passes` | first drafts that passed; counted separately, never repair attempts |
| `first_draft_unchecked` | decided attempts that stopped before the first check |
| `final_passes`, `final_pass_rate` | all passes, first draft or repair |
| `newly_broken_checks`, `repair_rounds_with_new_breaks` | checks that passed in the first draft and failed after the repair |
| `seconds_per_pass` | the decided attempts' seconds divided by their passes |
| `swap_seconds` | time spent checking reviewer absence before builder calls, plus builder and reviewer unloads and the builder reload around reviewer calls |
| `setup_failures`, `operational_aborts` | counted, but kept out of every rate |

The single arm has no repair round, so its first-repair pass rate is zero by
definition. Compare it through `first_draft_passes` and `final_pass_rate`.
Pilot attempts stay out of the open-ended review loop's cohorts and its
success bar.

## Before the first pilot night

These are lab steps. This change edits no Hermes profile, Ollama setting,
Nightshift configuration, schedule or launchd job.

1. Run `python3 -m playground check-pilot-first-run --arm solo` in the
   daytime. It needs no model and does not touch Pascal's gateway; see
   [private-gateway.md](private-gateway.md). A `PASS` line means the arm can
   start its gateway, pass the client's preflight and submit a run.
2. Confirm that Ollama can serve the 27B under the exact name the pilot
   expects. The arm's private gateway sends its model calls to the same local
   Ollama (`--ollama-endpoint`) that the residency checks read. If Ollama does
   not hold the builder after a run starts, every full-arm attempt stops with
   `builder_residency_unproven` before the 9B request.
3. Confirm the Ollama version pin.
4. Write the settings file (for example `~/.config/playground/env`) with the
   seven settings, readable by you and not writable by others, and pass it to
   `pilot-jobs --env-file`. Without it, define the seven settings in the login
   shell.
5. Read the first night's swap seconds before trusting the arms' timing.

## Limits

- The reload cost is unmeasured. If Hermes asks Ollama for different load
  options than the plain reload, Ollama may load the builder again inside the
  next builder request. That time stays on the arm's clock, but it is counted
  in the request, not in `builder_reload_seconds`.
- There is no cancellation canary for the 9B. In the normal flow, the swap's
  confirmation steps show that the 9B left memory. A killed worker during a 9B
  request is recorded as unproven release, which blocks later live attempts
  until release is proven.
- Nightshift may run the three jobs in any order. Each record names its arm.
- The tests use a fake Hermes that serves through a fake Ollama with one shared
  loaded-model list. They prove the order of requests, not real memory use.
