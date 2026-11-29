# P4R: Playground review loop

P4R adds a local reviewer that coaches the builder inside an attempt. The
deterministic checker remains the only pass/fail gate; the visual checker stays
deferred. The review process is due diligence and an attempt to raise the success
rate, not a lesser result. The review loop is tested with fake builder and
reviewer models. The separate Ollama client is limited to an admitted,
reviewer-only calibration night and the diagnostician pilot's full arm. It does
not enable live open-ended review in full or solo arms. No live Ollama request,
calibration night or pilot night has been run.

## Arms

`Spec.review` is a `Review` bound into the approved inputs, so an approval for one
arm cannot run another.

- `full`: builder plus reviewer. This is the headline, scored result.
- `solo`: builder only. Checker failures go straight to the builder. Solo
  baselines are unscored comparisons and never spend a rung failure. Solo is also
  the fallback if the success bar is missed.
- `calibration`: reviewer only, on rung 0, unscored. See below.
- `single`: the builder's first draft, checked once. It exists only for the
  diagnostician pilot, which also caps `solo` and `full` at one repair round.
  See [diagnostician-pilot.md](diagnostician-pilot.md).

The reviewer is named by its resolved model tags and digests and a reviewer
profile hash. The planned reviewers are the same 35B in a fresh conversation and
DFlash2 (`qwen3.8:27b-dflash2-nvfp4-64k`) as the paired comparison. A reviewer
identity change during an attempt is configuration drift.

## Rounds

`ReviewLoop` is passed to `run_attempt` in place of scripted actions. Each round:

1. The builder starts fresh from its starting pack. It may ask to read files
   (up to four steps per round) and then writes complete page files through the
   confined tools. It may write only `.html`, `.css`, `.js` or `.json` files in
   the workspace, never the shelf.
2. The independent checker runs once.
3. In the full arm, a separate reviewer conversation starts fresh from its pack
   and returns exactly two lines: `DIAGNOSIS` and `NEXT STEP`, in plain
   words, under 700 characters. A note with code, several steps, a wrong shape or
   too much length is dropped. The builder then gets the checker failures
   instead.

An attempt ends only on a checker pass, a hard limit, or the stuck rule: the same
failing check three rounds running with no change in its measured evidence. A
pilot attempt also ends when its bound round limit is spent. The
runner never reads the reviewer's words for control, so the reviewer cannot end
an attempt, pass it or extend a limit. A reviewer timeout, cut-off or bad reply
loses that round's note only; the request is cancelled and the attempt continues.
An identical reviewer pack is never sent twice (R19).

## Starting packs

Both packs stay within 32,000 estimated tokens, about half the 64k window, and
replies are capped to fit the rest.

- Builder pack: instructions, brief, approved previous-error feedback, the
  runner-written attempt log, the latest reviewer note (or checker failures),
  a manifest of page files, then requested reads and the files it last wrote.
  Files that do not fit are listed as omitted and can be read on request.
- Reviewer pack: instructions, brief, checker results, screenshot descriptors and
  page code. It never contains the builder's chat or reasoning.

The attempt log has one line per round: what changed, which checks failed, fixed
or broke, and the reviewer's next step or why there was none.

Screenshots are the checker's own reduced, fixed-seed captures, at most three.
They reach a reviewer only after the lab records a sign-off for that exact
comparison cohort. The sign-off stores the reviewer identity, all six fixture
names, the number of real catches confirmed, the lab signer and the timestamp.
Five confirmed catches are required. The automatic word-match score is recorded
and reported as an automatic screen. It is not a trust decision and cannot meet
the calibration bar or enable screenshots by itself.
Each sign-off is retained in history. The newest sign-off for a cohort controls
trust and the calibration bar, so the lab can correct an earlier count.

## Limits

One shared absolute time limit covers both roles (`Limits.elapsed_seconds`).
Each role has its own request allowance, for example builder 60 and reviewer 20;
together they must fit `Limits.requests`. A spent builder allowance ends the
attempt. A spent reviewer allowance only stops the notes. The record and the
terminal report show each allowance's limit and use.

## Records and reports

Each record gains a `review` section with the arm, reviewer identity, allowances,
the shared time limit, the stop reason and one entry per round. A round entry
lists changed files, failed, fixed and broken checks, whether a reviewer note
preceded it, the skills opened, the tools called and the reviewer's status. This
is the evidence for the morning pass on which skills and tools helped. Skills
stay frozen during runs.

Eval exports keep the arm and reviewer model in the `condition` column.

## Nights

Nightly scheduling and reservation rules belong to
[nightshift-p4.md](nightshift-p4.md). Paired arms on the same task open with the
same builder request, so each comparison arm uses its own distinct recorded
seed. The seed is stored with the attempt and exported in the `seed` column. The
arm is included in the eval condition. Each comparison arm gets one
attempt per task per night. A second attempt for that arm and task is refused
before any request, even when it changes the seed or adds error feedback.
Different reviewer identities are separate arms. Comparison attempts are never
retried. The next night is a new sample attempt.

## Calibration

`calibration_cases(fixtures, root, observe)` copies P3's rung 0 known-good page,
applies each of six one-defect edits (blank canvas, no mouse response, console
error, external request, timeout and cut-off output) and records the checker's
own result for each. `p3_observe(make_checker)` supplies that result from the P3
browser checker's calibration run. `Calibration(cases)` gives the reviewer the
page and generic checker results. The grader keeps a fixed rubric
that requires a positive diagnosis of the broken behavior. Each diagnosis can
match only its one fixture. Its automatic word-match score is a first screen
only. Lab must confirm at least five real catches and record a durable sign-off
for the matching full-process cohort before screenshot trust or the calibration
success-bar check turns on. No sign-off, or fewer than five confirmed catches,
keeps trust off and the local solo fallback active. Use
`Records.sign_off_calibration(cohort, confirmed_catches, signed_by="lab", signed_at=...)`
to record the decision. Build `cohort` with
`cohort_key_for_spec(spec, checker_version, "full", arm="full")`, the same key
used by the scoring report.

The reviewer receives no screenshots during calibration. The real browser
checker still renders and records each broken fixture. Its six diagnoses and
automatic word-match results are stored in the private attempt record for lab
review. Later full-arm reviewer requests receive screenshots only after the
matching lab sign-off is recorded.

## Live Ollama calibration

`OllamaReviewer` accepts one exact approved model name and digest. It resolves
that identity from Ollama's `/api/tags` inventory before admission and rechecks
it around every request. An untagged 35B alias is not rewritten to `:latest`.
The 35B candidate is accepted only as the exact installed
`qwen3.6-35b-a3b:latest` spelling. The reviewer instruction hash, canonical
name and digest are bound together.

Every fixture uses a fresh one-message conversation and one synchronous,
non-streaming `/api/chat` request inside the owned attempt worker. Requests use
`keep_alive: 0`, an explicit reply cap and no tools. The parent supervisor keeps
checking captain activity, protected jobs, memory and the night deadline while
the worker waits. Cancellation kills and reaps that worker. The record does not
treat a closed client connection as proof that Ollama stopped inference.

Lab runs a pinned-version cancellation canary before the six fixtures on the
first calibration night. Do not use that night's fixture results unless the
canary passes.
`python3 -m playground reviewer-canary` and `reviewer-calibrate` run the canary and
one calibration night. See [reviewer-live-calibration.md](reviewer-live-calibration.md).
Timeouts, dropped connections, incomplete replies, model errors, malformed
JSON, wrong model names, missing or invalid token counts, and empty content each
record one reviewer miss. The six-fixture calibration continues, and only the
checker and lab sign-off determine trust.

Nightshift calibration submissions declare exactly one reviewer model per job.
The declared peak must cover the selected reviewer or builder, whichever is
higher. `keep_alive: 0` prevents the reviewer model from remaining loaded after
its request. No comparison night or live run is part of this implementation.

## Scoring

`python3 -m playground score --records <private records dir>` groups closed
records into cohorts by rung, arm, builder model and profile, reviewer model and
profile, checker version and skills. Full-process, solo and each reviewer model
stay apart. For each reviewer model the fixed bar is:

- lab-confirmed calibration caught at least 5 of 6 broken fixtures for that
  comparison cohort;
- full process passes at least 15 percentage points more often than the matching
  solo baseline, over at least 10 decided attempts in each;
- rounds after a reviewer note break a previously passing check in no more than
  1 in 10, over at least 10 such rounds.

Too little data reports `insufficient_data`. A missed bar names the fallback:
checker failures straight to the builder, fully local. Aborts and setup failures
are counted but excluded from pass rates.

## Verification and limits

`./scripts/test` covers the loop with fake builder, reviewer and checker
services. A local fake HTTP server covers Ollama payloads, model inventory,
invalid replies and worker supervision. Those tests do not prove that a real
Ollama server stops inference after disconnect. The suite also covers note delivery, the reviewer's lack of control, rejected
notes, stalled reviewer requests, the shared clock, both allowances, the stuck
rule, pack size, screenshot trust, calibration's 5 of 6 boundary, paired-arm
nights and each part of the scoring bar. The calibration adapter is tested with a
stand-in for the browser checker. No real browser calibration, model reviewer or
night run has been performed. Those belong to later approved phases.

Comparison attempts at a rung do not count toward the three-failure pause until
each reviewer model's full arm and its matching solo arm have at least ten
attempts. After that sample is complete, the pause applies to scored failures.
Each comparison arm gets one attempt per task per night, with no retry inside
that sample. Outside the comparison sample, a failed night attempt still needs
new previous-error feedback before retry.
