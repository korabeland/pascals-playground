# Test conventions

These conventions apply to later phases. No test code exists yet, and the runner, language and exact test command are chosen in P1, which is not approved. This file fixes the shape those choices must meet. It follows the acceptance contracts in `docs/brainstorms/2026-11-03-pascals-playground-p0-amendment.md`.

## Rules

- One command runs the whole suite. It exits with a non-zero code on any failure.
- Tests never use a real model, the real network, the real clock, real Nightshift or Ollama, or Korab's real Hermes state. They use fakes.
- Tests never read Pascal's personal conversations, memories or vault content, and fixtures never contain them.
- A test for a named risk must fail if that risk is real. A passing test on an unrelated thing is not coverage. Each safeguard test says which broken behavior it would catch.

## Layout

```
tests/
  unit/              one file per module
  checker/           checker tests that load fixture pages
  fixtures/
    known-good/      pages that must pass
    broken/          pages that must fail, one defect each
  fakes/             fake clock, fake model service, fake Nightshift, fake memory readings
```

## Naming

- Test files: `<module>.test.<ext>`.
- Test names: `<thing>__<situation>__<expected result>`, for example `checker__blank_canvas__fails_with_blank_canvas`.
- Fixture names: `known-good/rung<N>-<what>` and `broken/rung<N>-<defect>`. A broken fixture holds one defect only, and its name is the defect.

## Checker fixtures

Every checker rule has a known-good page that passes and a deliberately broken page that fails. The checker must tell them apart.

Required broken pages, at minimum:

| Fixture | Expected finding |
| --- | --- |
| `blank-canvas` | nothing visible drawn |
| `no-mouse-response` | mouse changes neither state nor picture |
| `console-error` | console or page error |
| `external-request` | page makes a remote request during page execution; permitted R16 research fetches are not page requests |
| `timeout` | page does not finish loading in time |
| `truncated-output` | cut-off, recorded as its own failure kind |
| `broken-setup` | checker setup failure, with the rung's failure count unchanged |

Each rung also gets one broken page per named condition in its acceptance contract (for example, rung 3 gets a page that breaks the no-go zone rule and one that breaks frame-rate independence). A fixture file also records the finding the checker is expected to report, and the test compares against it.

## Visual-check calibration

The visual check (amendment, D11) is a model, so it gets tested against fixtures before it may judge anything. These tests are the one place a real local model runs, in a separate calibration run that is not part of the one-command suite. They use screenshots of fixture pages only.

- **Known-good set.** Screenshots of the known-good pages for each rung. The visual check must pass them.
- **One-defect broken set.** Screenshots of broken pages, each with one defect that is visible in a screenshot (blank canvas, missing numbers, boat outside the bottle, water that is a flat block of one colour, and similar). The visual check must fail every one and name the defect.
- **Held-out set.** Known-good and broken pages written after the visual check's prompt was fixed, and never used to tune it. Agreement with the expected verdict must be high.
- **Repeats.** Every page is reviewed several times. Every severe visible fault is caught on all repeats, and verdicts agree between repeats.
- **Ingestion controls.** These run first and prove the model really reads the image: a screenshot with a known word or colour block is described correctly, the same prompt with the image removed or blanked fails to give that answer, and a shuffled or swapped image changes the answer. A model that answers the same with no image fails the controls and is not scored.
- **Fixture expectations.** Each fixture records its expected verdict and, for broken pages, the expected defect. The calibration run compares against it and writes a report. The thresholds for "high" agreement are set when the fixtures exist.
- **Fallback.** If `qwen3-vl:4b` fails, the same calibration is run on `gemma-4-26b`. If both fail, the visual check stays off and the captain decides what happens next. No cloud model is used.
- **Separation.** Visual-check output is stored apart from the builder's score and is never placed in Pascal's retry feedback. A test checks that it is not.

## Fake clock and services

- A fake clock replaces real time. Tests advance it by hand, so a 120-minute limit or a 21:30 cutoff takes no real time. Tests use a time zone with daylight saving to cover America/New_York.
- A fake model service (also used to fake the visual check in the normal suite) can be told to stall, cut off, return the same request twice, or answer instantly. A stalled request must release the runner when the deadline passes.
- A fake Nightshift admission and fake memory, swap and power readings drive the memory envelope, the 06:00 cutoff and the protected-job boundaries.
- A fake captain message checks that Playground requests are cancelled within 2 seconds and that no Playground request goes ahead of the message.

## Records

- Record tests check that a record exists from the start of an attempt, and that a crash, kill or early stop still leaves a finished record.
- A test checks that every required field in the record contract is present. A test checks that a record is not edited after it is closed.

## Running

- The suite needs no network access and no installed models. If a real browser is needed for checker tests, the suite proves it works on a known-good page first and reports a broken browser as a setup failure, not a test pass.
- Long suites run in the background. Fix the test command in the repository README when P1 chooses it.
