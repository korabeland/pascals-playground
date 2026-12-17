# Playground runner

P1 provides an offline attempt runner and testable safety contracts. Phase 2 adds staged Pascal wiring for a loopback mock peer; [docs/pascal-p2.md](pascal-p2.md) owns its transport and activity contract. P5 adds an explicit Hermes v0.23 API path for rung-zero night attempts admitted by the Playground Nightshift tenant. It uses the named `playground` profile route and requires the server to report no enabled tools and only the frozen safety skill. It never reads `~/.hermes`; the API key and endpoint are explicit inputs. Live reviewer calibration limits and proof requirements are in the [P4R reviewer contract](review-p4r.md#live-ollama-calibration). Daytime inference stays disabled. P3's shelf and independent browser checker are described in [docs/checker-p3.md](checker-p3.md).

## One attempt

The caller supplies a fixed brief, profile hash, resolved model tags and digests, limits, time window and approval or admission reference. The runner checks these inputs, creates the durable start record, then launches one worker in its own process group. The supervisor remains outside that group and owns the record. The worker waits for acknowledgement that each log entry was committed before starting the associated request or tool.

The service interfaces support nonblocking start, poll and owned-request cancellation. The fake gateway can answer instantly, stall, cut off, duplicate a reply, crash or be killed. An attempt processes a sequence of small requests and file operations, then runs an independently supplied deterministic check. P1 does not turn a model response into executable code. P2 connects the reviewed mock request path without replacing the policy and record contracts.

The supervisor closes the record after normal completion, an exception, a worker crash, SIGKILL or its independent elapsed-time backstop. Cleanup targets only the worker's own process group. On macOS, a missing or exited group can return either `ESRCH` or `EPERM`; cleanup falls back to the owned child handle, reaps it, and verifies exit. Tests also prove a real blocked tool stops while an unrelated process remains alive.

If the supervisor itself is interrupted, the independent `recover` command finishes abandoned records. An operating-system lock identifies a live supervisor, so recovery never guesses from a potentially reused process ID. Recovery is explicit in P1; nothing schedules it. For staged Pascal watchdog cleanup and retry fencing, see [docs/pascal-p2.md](pascal-p2.md). Live automatic recovery remains unapproved.

## Admission and priority

Admission reads supplied host state before starting and rechecks it after setup, immediately before reserving the attempt. Every model request checks memory and configuration again. While running, memory is sampled at least every two seconds; priority is checked every quarter second. Samples older than five seconds, future samples and unknown priority fail closed.

Admission requires normal pressure, mains power, an awake guarantee for the entire cap, and at least 14 GiB free: 4 GiB reserve, 4 GiB for browser/tools and 6 GiB for model growth. The envelope is fixed in P1. Tool allowance defaults to 2 GiB and must be between 1 and 3 GiB. Nothing reduces the envelope to fit.

The worker stops for non-normal pressure, less than 4 GiB headroom, swap growth of at least 0.5 GiB within 30 seconds, stale readings, lost mains, lost lease, or its own measured memory breach. Live diagnostician pilot runs may continue under warning pressure after normal-pressure admission and may exempt swap growth during the eligible initial builder load; the [pilot contract](diagnostician-pilot.md) defines that window. Every other run stops on warning or qualifying swap growth. Own memory above 10 GiB or tool memory above the declared allowance is a failed attempt. A simultaneous external-pressure signal cannot hide the attempt's own breach. Unknown memory attribution is conservatively a failure; only affirmative external attribution makes pressure or swap preemption an operational abort. Real memory measurement and attribution remain prerequisites for later live integration.

A captain signal closes a sticky lease. Closing the lease and submitting work share one lock. A closed lease cancels only owned requests and tools and admits no replacement request. Unknown activity, an active protected job, a protected start within ten seconds, or a 35B eval closes admission. The protected signal stays closed until the provider explicitly reports the job finished. P1 does not cancel, queue, reroute, load or evict any other workload.

The fake-service tests prove cancellation acknowledgement within two seconds of the signal's source timestamp, including detection delay between polls. A missing source timestamp cannot certify that target. Failure to acknowledge is recorded explicitly and does not reopen admission. Phase 2's mock-only cancellation proof and its limits are documented in [docs/pascal-p2.md](pascal-p2.md).

## Windows, approvals and limits

Night admission is restricted to 22:00 through 06:00 Eastern, with a 120-minute maximum including cleanup. Day admission starts at 07:15, after both standup and night handback, and reserves enough time to finish before 21:30. Daytime caps cannot exceed 20 minutes. UTC timestamps and the `America/New_York` zone handle daylight saving; the repeated autumn hour belongs to the same night.

A daytime approval names the captain, approval ID and time. It covers the brief, profile and model digests, all settings, shelf and skill hashes, previous errors, limits and exact window. It expires after 15 unused minutes. State and approval are checked again immediately before work starts. A persistent reservation makes the approval single-use even after a crash. A restart needs a new approval. P4's Nightshift reservation and retry rules are documented in [docs/nightshift-p4.md](nightshift-p4.md).

Default caps are 16 requests, 64 tool calls, 2,048 reply tokens, 120 seconds per request and 30 seconds per tool. Each record stores the effective caps. Work stops two seconds before the total elapsed cap to leave room for cancellation. Cleanup is included in the measured total, and the supervisor has an OS-time backstop if an adapter violates the nonblocking interface. These are offline defaults, not authority to deploy a profile with those settings.

Duplicate or foreign response IDs fail. Reply truncation has its own `cut_off` outcome, separate from other reply-limit failures. P4's rung retry rules are documented in [docs/nightshift-p4.md](nightshift-p4.md).

## Tools and outside access

The real tool adapter offers only read, write and list operations in a new, empty directory outside the repository. It rejects absolute paths, traversal and symlinks that escape that directory. It never exposes a shell, arbitrary executable, package installer, model client or research URL.

The adapter starts a fixed Python helper under the Mac's installed `sandbox-exec`. Its policy denies network access, including loopback, and denies reading or writing personal directories, records and the repository. Read access is limited to the workspace, the interpreter, system runtime libraries, the root directory itself and required device files. The Python loader needs access to the root directory. Directory access does not grant access to files beneath it. Framework installations use their actual runtime binary, avoiding a launcher that would need additional process authority. Only the workspace and `/dev/null` are writable. The helper inherits no credentials, proxies, Python paths or plugin configuration.

The helper accepts at most 64 KiB of input content, bounds read and output sizes, and applies CPU, open-file and individual-file limits. It cannot execute the content it writes. A missing or broken sandbox is a setup failure; there is no unsandboxed fallback. Tests use a working read/write control, then require access-denied errors for outside-file reads/writes and TCP/UDP attempts. A refused connection alone would not prove confinement.

Open-web research is a separate stage allowed by R16. P1 supplies no research stage or fetch operation, and records research separately as an empty list. Any later research adapter must preserve that separation and must not introduce a build-stage network exception.

## Private records and counting

The reserved live record location is `~/Library/Application Support/PascalsPlayground/records`, shown in Finder as the user's Library, Application Support, PascalsPlayground, records folder. P1 never creates or uses that live location. Tests and the recovery command use explicit records directories outside the repository, and paths resolving into the repository are rejected.

Records use SQLite transactions with write-ahead logging and full synchronous commits. The start snapshot precedes every gateway call, including identity inspection. Events capture request and reply content, tool calls, configuration, memory traces, limits, timestamps, checker evidence and cancellation. A crash preserves the last committed elapsed time and observation. The final snapshot contains every field in the P0 record contract and a written grade. No personal conversation, memory or vault is read or included.

The start snapshot, event history and closed result are immutable through the record API and database guards. Corrections are separate entries referencing the original attempt. A finalizer is idempotent and cannot replace a closed result.

Own time, request, reply, tool or memory breaches count toward the rung's failure limit. External captain activity, a protected boundary or proven external memory pressure produces an operational abort without spending a failure. Setup failures do not count. Rung 0 is unscored. After three scored failures, admission pauses that rung.

## Bounded reuse check

Read-only inspection covered Nightshift's admission and workledger, the evals cancellation fence, Perian's model lock and sandbox policy, and installed tools. Reused installed macOS `sandbox-exec` with tighter file-read scope; adopted admission and cancellation patterns without importing live code. The live ledger, scheduler lock and model proxy were rejected as runtime dependencies because they would couple P1 to active services. P1 copied no runtime code. P2 includes a pinned snapshot of the separate Pascal adapter; its provenance is documented in `docs/pascal-p2.md`.

## Validation and later boundaries

`./scripts/test` runs the full offline suite on macOS. Lint and formatting checks are documented in the README. The suite covers start-before-model ordering, crash/kill recovery, immutable closure, admission, every resource cap, approval and digest drift, duplicate fencing, priority, two-second fake cancellation, daylight saving and real tool isolation. CI runs the same suite on macOS; no test loads or calls a model.

The staged P2 transport and activity wiring are tested against mocks. A live peer, live memory attribution, installation of the captain hook and approved automatic recovery remain prerequisites for any P2 live use. P5's Hermes path and its proof limits are documented in [docs/p5-live.md](p5-live.md). P3's checker is documented in [docs/checker-p3.md](checker-p3.md), and P4's build-only Nightshift tenant is documented in [docs/nightshift-p4.md](nightshift-p4.md). No theme or site is built here.
