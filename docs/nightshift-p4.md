# P4: offline Nightshift tenant

P4 builds job data and rehearses admission and preemption. It installs nothing,
submits nothing and calls no model. The tenant accepts only night specifications
with a declared 1–2 GiB peak. The tool allowance cannot exceed that peak. This is
an offline trial envelope, not a measured budget for a real model.

`Tenant.prepare(command)` returns the bound runner specification and a validated
Nightshift job dictionary. `job_toml(data)` renders the inline `[job]` table in
memory. Neither function writes a job file or executes the command. Tests use
`/usr/bin/false` as an inert command declaration; they never execute that job.
P4 has no production launch command or submission switch. P5 later added explicit
submission through Nightshift's own command; see [p5-live.md](p5-live.md) for the
live path and its limits.

A captain approval binds the rung, brief, model digests, profile, limits and other
work inputs through `rung_binding(spec)`. It excludes retry feedback and the
nightly window, so an unchanged approved rung can be retried on a later night
without another per-run approval. Changed work inputs invalidate the approval.
The runner's private transactional reservation permits up to three sequential
attempts per Eastern night (captain decision of 2026-11-05, "Approve, several
nightly"), including rung zero and failed or interrupted attempts. Each slot is
spent by any started attempt. An attempt is refused while another attempt's
supervisor is still running, so attempts never overlap. Identical work inputs
cannot repeat within a night, and review arms that would open with the same
builder request need a distinct recorded seed or other input. Setup failures
before reservation do not consume an attempt. Each attempt keeps the 120-minute
night cap, and the tenant still refuses work while captain work is pending or
active. After any failed attempt at a
rung, a night retry of that rung needs non-empty `previous_errors` that differ
from the last failed attempt, whether that attempt ran by day or night. P4R
comparison samples instead allow one attempt per arm and task each night, with
no retry inside the sample; see [review-p4r.md](review-p4r.md). The
diagnostician pilot's three arms follow the same rule, and a night holds one
pilot task or one P5 attempt; see [diagnostician-pilot.md](diagnostician-pilot.md).
Repeating the same inputs is refused. A Nightshift retry cannot bypass the reservation.

The tenant defaults to a read-only schedule reader that runs
`python3 -m nightshift.occupancy` in the explicitly configured
`PLAYGROUND_NIGHTSHIFT_CHECKOUT` directory. It accepts one complete JSON snapshot
with the exact `ScheduleState` and `ProtectedJob` fields. Missing checkout,
command failure, timeout, malformed data, extra or missing fields, or an
incomplete owner set produces an unknown observation and closes admission. The
reader has a four-second timeout. Tests can still inject a synthetic schedule
callable; they never invoke the real collector. The collector itself reads
Hermes cron, Perian spine, launchd and Nightshift metadata without writing to
those systems. No queue submission or live Playground run is enabled.

Missing owners, stale observations, and pending or active captain work close
admission. An active job closes admission unless it is a launchd service with no
scheduled countdown, or Nightshift's supervisor with no countdown. For a pilot
attempt that Nightshift launched, Nightshift's foreman-tick with no countdown is
also exempt; Nightshift sets `NIGHTSHIFT_PYTHON` for every job it launches, and
that variable marks such an attempt. Any other active foreman-tick still closes
admission. A job
scheduled within ten seconds also closes admission, except an inactive launchd
job or an inactive Nightshift foreman-tick or watchdog whose countdown is exactly zero.
During pilot attempts only, an inactive Perian aux-watchdog or stall-alert job
with an age-adjusted countdown from zero through ten seconds does not close
admission. Active or overdue Perian jobs remain protected, as do these jobs
during reviewer calibration. Each job carries its owner, name and activity or
countdown. The tenant also checks the underlying runner host.

Nightshift owns the 22:00–06:00 window. The tenant uses an anchored 06:00 deadline,
including across daylight saving changes. It calls Nightshift's actual
`gather_admission_inputs` and `evaluate_admission`, alongside the conservative
approved ceiling `48 - 4 - max(9, live aux GiB)`. Smaller configured budgets remain
binding. Every preparation uses Nightshift's actual `validate_submission`, with
that live ceiling. Preparation checks admission; running priority polls check
protected jobs and schedule state. Any refusal is sticky for that tenant
instance. Unknown readers fail closed.

The existing runner cancels only its owned request and tools. Its process
supervisor supplies the existing kill backstop. At 06:00 the tenant refuses work
through 06:30 and beyond; it has no restore, cleanup, eviction or sunrise API.
A failed dawn observation refuses admission. Nothing from Playground attempts to
repair the handback or compete with the independent sunrise.

## Reports and optional comparisons

Newly closed records contain a structured `report`, including recovered
abandoned attempts. Exports derive the same summary from older terminal snapshots
that predate this field, without changing those immutable records. The report
records the outcome, written grade, checker, resources, approval, model identity
and start/end times in the existing private database.

`export_evals(records, attempt_id)` is an explicit optional export. It writes only
`playground-evals.csv` under that private records root. The wide columns follow
evals' vocabulary, with unknown measurements left empty. Rows identify the
Playground harness and offline condition. Repeated exports do not duplicate a
run. The writer refuses symlink and hardlink destinations and nonprivate files.
It accepts no destination path and never imports the original evals writer.
Original evals results remain separate.

## Verification and limits

The full offline suite is `./scripts/test`. It replays the 21:30 exclusion, the
06:00 boundary during a pending request, the sunrise exclusion interval, failed
dawn observations, captain arrivals, lost admission and each enabled protected
job named in the approved plan's inventory. Both approaching and active job
signals are exercised. Disabled definitions and unscheduled stub plists are not
activated. These are synthetic occupancy replays, not proof of loaded timer
parity or of the external collector's live output. Existing process and
sandbox tests cover the runner's owned-process backstop. No real Nightshift
kill or model restore is tested.

The optional compatibility test imports only code from an explicit Nightshift
checkout. All configured phase, heartbeat and stop-flag paths point to temporary
synthetic state; the residency client is fake. It remains skipped by default.
Run it with:

```sh
PLAYGROUND_NIGHTSHIFT_CHECKOUT=/Users/korabeland/ai-workstation/nightshift ./scripts/test
```

The normal suite explicitly skips that external-checkout proof. The compatibility
test accepts the rendered job with Nightshift's real parser and validator,
rejects unsupported priority and excessive peaks, and exercises the real
admission calculation with stale watchdog, stop-admitting and dawn inputs.

## Separate Nightshift work required before live use

This P4 offline proof did not submit jobs or prove queue ordering. P5 adds
explicit submission through Nightshift, but this document does not certify that
the queue keeps captain work ahead of Playground after a later captain arrival.
Nightshift's read-only occupancy collector supplies the occupancy and dawn data
that the Playground reader consumes. See [p5-live.md](p5-live.md) for the current
submission contract and its proof limits. P6, P7 and R17 remain separate approval
gates.
