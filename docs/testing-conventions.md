# Test conventions

P1 uses Python 3.11 or later, with standard-library runtime code and pytest for tests. The complete test command is `./scripts/test`. These conventions follow the acceptance contracts in `docs/brainstorms/2026-11-03-pascals-playground-p0-amendment.md`.

## Rules

- One command runs the whole suite. It exits with a non-zero code on any failure.
- Policy tests never use a real model, the real network, the real clock, real Nightshift or Ollama, or Korab's real Hermes state. They use fakes, except the staged Pascal contract tests use an explicit loopback HTTP mock peer and real Python monitor timing. No outside network or model is contacted. Kernel and process lifecycle tests necessarily execute real local processes, with bounded OS waits. Their business deadlines and admission readings remain fake. Network denial probes use an unserved loopback address and require an access-denied error, rather than connection refusal; no peer or outside network is used.
- Tests never read Pascal's personal conversations, memories or vault content, and fixtures never contain them.
- A test for a named risk must fail if that risk is real. A passing test on an unrelated thing is not coverage. Each safeguard test says which broken behavior it would catch.

## Layout

```
playground/
  contracts.py       immutable inputs and service interfaces
  gates.py           admission, limits and sticky request lease
  records.py         private durable records and recovery
  runner.py          worker process and separate supervisor
  sandbox.py         confined file tools
  fakes.py           fake clock, gateway, checker, tools and host signals
  transport.py       explicit allow-list and supervisor-owned cancellation
  review.py          P4R review loop, starting packs and reviewer calibration
  scoring.py         P4R cohorts, the fixed success bar and the pilot's per-arm measures
  model_swap.py      one local model at a time for the pilot's full arm
  pilot.py           pilot-arm and pilot-jobs commands
  private_gateway.py an arm's own Hermes gateway: staging, lifecycle, memory reading
  gateway_guard.py   separate process that reaps that gateway when the arm ends or dies
  first_run.py       check-pilot-first-run: the daytime first-call check
  model_stub.py      loopback stand-in for the model server
  pascal/            frozen Pascal adapter with source hashes
tests/
  conftest.py        shared offline attempt setup
  test_runner.py     policy and public runner behavior
  test_pascal.py     staged mock transport, activity, cleanup and recovery
  test_records.py    durability, crash recovery and immutability
  test_sandbox.py    real kernel confinement and owned-process cleanup
  test_review.py     P4R loop, packs, limits, calibration and scoring with fakes
  test_pilot.py      pilot arms, swap order, night rules and scoring with fakes
  test_pilot_live.py pilot commands against fake Hermes, Ollama and Nightshift
  test_private_gateway.py  the private gateway against a fake Hermes: isolation, arm-kill cleanup, network confinement
  test_first_run.py  the daytime first-call check
```

P3 checker tests and page fixtures use `tests/checker/`, `tests/fixtures/known-good/` and `tests/fixtures/broken/`. Broken fixtures contain an exact expected finding and one deterministic edit to a known-good page. The materializer refuses ambiguous edits. The fakes power the runner safety tests, so they live in the runtime package rather than being duplicated under tests.

## Naming

- Python test files: `test_<module>.py`.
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

## Fake clock and services

- A fake clock replaces real time. Tests advance it by hand, so a 120-minute limit or a 21:30 cutoff takes no real time. Tests use a time zone with daylight saving to cover America/New_York.
- A fake model service can be told to stall, cut off, return the same request twice, or answer instantly. A stalled request must release the runner when the deadline passes.
- A fake Nightshift admission and fake memory, swap and power readings drive the memory envelope, the 06:00 cutoff and the protected-job boundaries.
- A fake captain message checks that Playground requests are cancelled within 2 seconds and that no Playground request goes ahead of the message.

## Records

- Record tests check that a record exists from the start of an attempt, and that a crash, kill or early stop still leaves a finished record.
- A test checks that every required field in the record contract is present. A test checks that a record is not edited after it is closed.

## Running

- The suite needs no outside network access and no installed models. The Pascal contract tests start only their own loopback mock peer. If a real browser is needed for checker tests, the suite proves it works on a known-good page first and reports a broken browser as a setup failure, not a test pass.
- Long suites run in the background when the execution environment supports it. The full test command is `./scripts/test`.
- The full safety suite requires macOS with `/usr/bin/sandbox-exec`. The command fails on other hosts instead of claiming kernel confinement passed. CI uses macOS and runs the same command. Dependencies may be installed during CI setup; the test run itself needs no external access.
- Run `ruff check playground tests` and `ruff format --check playground tests` before handoff. `pytest==9.0.3` and `ruff==0.15.7` are development dependencies; the runner has no third-party dependencies.

## P3 local browser host

The full command remains `./scripts/test`. Configure `PLAYGROUND_BROWSER_CONFIG` with an explicit private JSON file containing absolute `node`, `playwright` and `chromium` paths for the existing approved host. No test installs or downloads a browser. `PLAYGROUND_PROOF_ROOT` can retain private calibration results and reduced screenshots in an explicit scratch directory.

When the host is not configured, the browser group is explicitly skipped as requiring the local host. The ordinary non-browser safety tests still run in hosted Mac CI. The existing Nightshift checkout proof remains separately opt-in. CI green does not establish browser coverage. A configured but broken or changed host fails readiness; the suite does not silently skip that failure. The local suite must discriminate the known-good and one-defect fixtures before checker use.

P3's fixture suite advances both the explicit simulation clock and native browser timers. It covers late console/page errors and blocked requests, controller loss, browser cleanup and limit sampling during a long check. Host, shelf, parent provenance and round-result hashes remain part of the private evidence. See [checker-p3.md](checker-p3.md).
