# Phase 2 staged Pascal wiring

The runner now admits two transports: the in-process fake and the frozen Pascal mock adapter. A transport name alone cannot enable another client. The staged adapter must share the same activity object with its priority host and monitor. No live-enable switch exists. Daytime inference remains disabled.

## Frozen dependency and caller boundary

`playground/pascal/` is based on `integrations/playground/` from pascal-setup revision `ba3fe6936f6054d44403b6fa187fa73180b1b00d`. `SOURCE.json` records the original hashes and the local activity-lock patch, which keeps shared state accessible after process death. The test profile under `tests/fixtures/pascal-profile/` comes from that same revision. Ruff excludes the frozen module bytes; our integration and tests remain linted. Keeping this small dependency here lets private-repository CI exercise the exact client without fetching a sibling private repository.

A caller constructs the explicit `StagedIntegration` with a profile source, a fresh private staging directory, host readings, loopback mock endpoint and frozen mock identity. `Services.staged_pascal` binds its gateway, shared priority host and monitor to the runner. The caller supplies a clock whose monotonic readings use OS monotonic time. Construction does not start the monitor or contact the peer. The runner owns the monitor lifetime, starting it in the supervisor after the durable start and fork. The hook `before_human_turn` signals activity before dispatching its caller's original turn. No hosting gateway is installed or patched here.

The copied adapter requires HTTP on `127.0.0.1`, an explicit unprivileged port other than 11434, and the `playground-p2-mock-v1` protocol. Identity binds the frozen profile, model tag and `mock:` digest. Each model request checks the peer identity again. Redirects, credentials, arbitrary paths and live model digests are refused. There is no inherited conversation, memory, credential, fallback model or model-side tool access.

## Durable ordering and cancellation

The start record precedes every runner service call. The supervisor commits each request intent before acknowledging dispatch. It also registers the request ID under the adapter's owner before that acknowledgement. Records report the actual loopback mock policy, rather than claiming an in-process fake.

The supervisor watches the shared activity signal independently of worker polling. A captain turn, recent Mac input or an unknown signal closes admission and stops only the owned worker group. A separate supervisor control client releases only registered Playground request IDs under the original owner. Local process completion and the owned upstream-release acknowledgement are recorded separately. Both are required for cancellation success, measured from the source signal within two seconds. Normal worker cleanup and supervisor cleanup share the same budget.

Missing or foreign release acknowledgements produce `upstream_release_unproven`. Later attempts using the same records store are fenced, including fake attempts. There is no automatic reset or retry. Worker crash and kill still cause owned upstream cleanup and durable finalization. If the supervisor dies, the worker's parent-death watchdog kills its own process group. That local termination cannot prove upstream release, so explicit recovery closes the abandoned record as `upstream_release_unproven` and keeps retries fenced. Recovery never infers upstream release from a closed socket or guesses process ownership from a reused PID.

## Evidence and boundaries

The public `run_attempt` tests use the actual frozen HTTP client and a mock peer that treats upstream release separately from local completion. They cover start ordering, fresh requests, captain-message and input-age preemption, missing and foreign receipts, a real confined blocked file tool, unrelated-process survival, worker death, supervisor death and recovery. The real CoreGraphics call is checked separately without synthesizing desktop input. Tests use only synthetic host readings and content.

Python remains the runner and signal reader. The timed monitor tests meet the two-second target, so no Swift helper is added. These checks do not certify actual desktop-input-to-live-inference release. No live model, Ollama, Hermes home, launchd, Nightshift, deployment or visual checker is involved. Live memory attribution, a real peer with proved upstream release, the hosting gateway hook, live recovery and separate approvals remain outside this staged change. P3 and P5 through P7 remain outside the P4 change; the build-only Nightshift tenant is documented in [docs/nightshift-p4.md](nightshift-p4.md).
