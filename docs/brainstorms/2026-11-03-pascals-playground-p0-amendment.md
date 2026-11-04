---
date: 2026-11-03
topic: pascals-playground
amends: 2026-10-23-pascals-playground-requirements.md
phase: P0
---

# Pascal's Playground: Phase 0 amendment

## Summary

This amendment records the captain's decisions of 2026-11-03 on the build plan. It also fixes the approval and record rules, and the pass conditions for rungs 0 to 3. It changes the requirements document, and that document now points here. Where the two disagree, this amendment wins, and the superseded wording in the requirements has been edited to match. Decision D11 (2026-11-04) later replaced the captain-feel rule with a visual check; see the D11 row and the Visual check section.

Only Phase 0 (P0) is approved. P0 is documents only: this amendment, the record and approval contract, the acceptance contracts, and the test conventions in `docs/testing-conventions.md`. Phases P1 to P7 are not approved. Nothing in this change builds a runner, profile, scheduler, checker or site page. After this amendment is reviewed, P1 and later come back as a fresh captain decision (held as `pascals-playground-p1-approval`).

---

## Decisions and where they land

Each decision keeps its date so it can be traced. D1 to D7 were made on 2026-11-03 against the build plan. S1 to S3 were settled earlier the same day. D11 was made on 2026-11-04, after judge research, and amends D7.

| ID | Date | Decision | Where it lands |
| --- | --- | --- | --- |
| D1 | 2026-11-03 | Plan scope: "Phase 0 only". P0 is dispatched now. P1 to P7 are not approved. | Summary above; Phase boundary below |
| D2 | 2026-11-03 | Run times: "Night free, day asks". One local-only attempt per night under Nightshift admission, no per-run approval, never displacing captain jobs. Every daytime attempt (20 minutes at most) needs per-run captain approval. | Run times; Approval matrix; supersedes R10, R15, R18 wording |
| D3 | 2026-11-03 | Memory: "Cautious, tune later". 4 GiB reserve, plus 4 GiB for browser and tools, plus 6 GiB for model growth. After rung 0 measurements, the lab may propose a tighter envelope for approval. | Memory envelope; supersedes R24 wording |
| D4 | 2026-11-03 | Failed attempts: "Keep private". Private records with written grades. Only passed rungs become site candidates. | Records; Publishing; supersedes the public failure archive wording |
| D5 | 2026-11-03 | Later themes, once rung 3 is approved: Two homes, one globe; Pascal's Nebula in 3D (approved names and counts only); The Firstmate's ship. Not approved: the cognitive debt tower. | Later themes; supersedes the seed theme list |
| D6 | 2026-11-03 | Publishing: "Allow, review each". Playground pages only: scripts allowed, size cap raised, all dependencies vendored, and the captain approves each page before it goes public. | Publishing; supersedes the scope boundary on the publish safety spec |
| D7 | 2026-11-03 | Rung 3 acceptance: "Key rules plus your eye". The checker tests named physics invariants. ~~The captain judges feel.~~ The feel clause is superseded by D11. The named-physics-invariants rule stands. | Acceptance contracts, rung 3 |
| D11 | 2026-11-04 | Visual checker: "Let's just make sure there is a visual checker beyond the code autocheck", instead of embedding the captain's taste. It "can fail": an attempt passes only if both the code check and the visual check pass. Rung 3 feel: "No, drop it"; the captain no longer judges feel before a pass, but still approves each page before it goes public (D6). Model: "Local Qwen3-VL" (qwen3-vl:4b), Gemma next if it fails calibration, no cloud model. | Visual check; Acceptance contracts; Records; supersedes D7's feel clause |
| S1 | 2026-11-03 (earlier) | Cancel target: Playground model requests are cancelled within 2 seconds of a captain message. If 2 seconds cannot be proven, daytime inference stays off. | Run times; Human priority |
| S2 | 2026-11-03 (earlier) | The resident 35B and 9B pair is kept through the pilot with no model swaps. By day, attempts use them as loaded and never swap, load or evict a model. At night, Nightshift's existing unload and night-load rules apply unchanged. | Run times; supersedes the R7 open question on 35B or 27B |
| S3 | 2026-11-03 (earlier) | Playground pages live under `/playground/` on korabeland.github.io, staged locally only in v1. | Publishing; supersedes the scope boundary on the public home |

The "35B" and "9B" are models already resident in Ollama. They are named by size, as in the requirements. The 35B is a Qwen 3.6 model. The 9B is a Qwen 3.5 model (`qwen3.5-9b`), not Qwen 3.6.

---

## Phase boundary

- P0 (approved): this amendment, `docs/testing-conventions.md`, and edits to the requirements document and README that keep them consistent.
- P1 to P7 (not approved): runner, durable records, profile, shelf, checker, Nightshift adapter, rung 0 deployment, rungs 1 to 3 runs, daytime model swaps. None of these is implemented or scheduled by this change. Each needs a new captain decision.
- Not part of P0: any change to korabeland.github.io, `~/.hermes`, Nightshift or evals, and any model operation.

---

## Run times

**Night.** Nightshift owns the window from 22:00 to 06:00. At most one scored attempt per night, local-only, with no per-run captain approval. It runs only if Nightshift admits it, and only on spare capacity after captain-requested jobs. It never moves, delays or evicts a captain job, and never runs beside a 35B evals job. A night attempt lasts at most 120 minutes, counting research, build, code check, visual check, report and cleanup. The builder must finish by about minute 100 so the visual check (D11) fits. All of its processes must be registered so the 06:00 handback can stop leftovers.

**Day.** Every daytime attempt needs the captain's approval for that single run. A daytime attempt lasts at most 20 minutes, counting cleanup. Rules:

- No daytime start before 07:15, and only after the morning standup has finished and today's night handback has been recorded.
- A daytime build run must finish, including cleanup, before 21:30. Its screenshots and code-check result are saved for the visual check on the next night; no daytime model load is needed.
- Playground admission closes at least 10 seconds before any protected scheduled job starts. It stays closed until that job finishes. Unknown activity, a missed launch or an unavailable signal means no admission.
- By day, the resident 35B and 9B models do the work. Playground never swaps, loads or evicts a model during a daytime attempt. At night, Nightshift's existing unload and night-load rules apply unchanged (S2).

**Human priority (S1).** A captain message wins over any Playground request. The target is to cancel Playground's own model request and tools within 2 seconds of the message, and to admit no Playground request ahead of it. Playground never cancels, queues or reroutes the captain's work. Until that behavior is proven in a test, daytime inference is disabled. Local previews and offline preparation may continue.

**Counting.** Every failed scored attempt, day or night, counts toward the rung's three failed attempts (R12). A stop caused by the attempt exceeding its time, tool, reply or memory limit is a failed attempt. Only external preemption counts as an operational abort that does not count: a captain message, a protected job boundary, or memory pressure the attempt did not cause. Setup failures also do not count (R23, AE5). All stops are recorded.

---

## Memory envelope (D3)

Before every attempt and before every model request, and every 2 seconds while running, the job reads memory pressure, free memory, swap and power. A reading older than 5 seconds counts as stale.

An attempt may start only if all of these hold:

- Memory pressure is normal.
- The Mac is on mains power.
- Projected extra memory (browser and tools 4 GiB, model growth 6 GiB) plus a 4 GiB reserve fits in the free memory measured at that moment.

The job stops, cancels its model request, stops its own processes and finishes its record if any of these happen: headroom falls below 4 GiB, pressure reaches warning or critical, swap grows 0.5 GiB within 30 seconds, mains power is lost, readings go stale, or the Playground lease is lost. It never restarts Ollama or evicts a human model to recover.

These numbers are starting values. After rung 0 measurements, the lab may propose a tighter envelope. The captain must approve any change. Nobody lowers the envelope without measurements.

---

## Records (D4)

Every attempt, passed or failed, gets one private record. Records stay outside this repository and are never committed here. P1 fixes the storage location. Records never hold Pascal's personal conversations, memories or vault content.

A record is written when the attempt starts, before any model work, and a separate supervisor finishes it if the run crashes or is killed (R22). After it is closed it is not edited. A correction is a new file that points at the old one.

Each record holds:

| Field | Content |
| --- | --- |
| Identity | Attempt ID, parent attempt (for a retry or resumption), day or night, rung number, theme |
| Approval | For a daytime attempt: the approval reference (ID, time, who approved, brief and model digest it covers). For a night attempt: the Nightshift admission reference |
| Model and profile | Profile name and configuration hash, each model's tag and digest, effective settings (applied versus unsupported), reply cap and deadlines |
| Local-only proof | Evidence that inference and build/page requests stayed local: resolved model tags, network log, and the page checker's result. Record permitted R16 open-web research fetches separately; they are not remote inference or build/page requests. |
| Time | Start and end, in UTC and Eastern, plus any interruption |
| Resources | Measured peak and trace of memory, pressure and swap, set against the envelope above; request count, tool calls and elapsed time against the limits |
| Brief and inputs | Rung brief hash, shelf manifest, skill hashes, and any previous-attempt errors given to Pascal |
| Checker | Checker version, setup check result, each named check with pass or fail and evidence, and the code check's verdict |
| Visual check | Model tag and digest, calibration reference, screenshot hashes, the verdict and the model's written findings, and the final combined verdict. Until the verdict is recorded, a daytime attempt reads "awaiting visual check". Recorded apart from the builder's score and never given to Pascal |
| Outcome | Awaiting visual check, passed, failed (with the failure kind: cut-off, broken page, timeout, memory or limit stop, other), setup failure, or external-preemption operational abort |
| Written grade | The lab's written grade of the night (R27), including what new way of getting stuck appeared, if any |
| Log | Full request and conversation log (R25) |

An attempt record with no written grade is incomplete. A daytime attempt with a code-check result stays "awaiting visual check" and is neither passed nor failed until the next night's visual verdict is recorded. An attempt is final only when the code check and visual check have both ruled. No attempt waits on a captain verdict (D11).

---

## Approval matrix

| Action | Who approves | When |
| --- | --- | --- |
| Night attempt (local-only, one per night) | Nobody per run. Nightshift admission decides | No captain job displaced; inside the night plan |
| Daytime attempt (20 minutes at most) | Captain, per run | Before the run. Approval covers one brief, one profile and model digest, the caps, and the window. It lapses after 15 minutes unused, or if any of these change. State is rechecked immediately before the start, and a restart or changed configuration needs a fresh approval |
| New rung or proposed build | Captain (R2) | Before it joins the ladder |
| New skill or change to the build profile | Captain (R8, R17) | Before it is used or deployed live |
| Tighter memory envelope | Captain | After rung 0 measurements |
| Any later phase (P1 and on) | Captain | Fresh decision, `pascals-playground-p1-approval` |
| Making a page public | Captain, per page | After the page has passed and been reviewed (see Publishing) |
| Daytime model swap | Not allowed during the pilot | Needs a new decision |

Passing a rung is not public clearance. Failing a rung is not public at all.

---

## Acceptance contracts

These pass conditions are fixed. Changing one needs an amendment that the captain approves. They apply to the checker, which runs outside Pascal (A3, R11) and never to Pascal's own judgement of its page. The checker has two parts: the code check (C1 to C8 and each rung's conditions) and the visual check (D11). An attempt passes a rung only if both pass. A daytime attempt with a passing code check remains "awaiting visual check" until its screenshots are judged on the next night; it is neither passed nor failed before then.

### Pages report their state

A checker cannot read a canvas. So every page exposes a function `window.playgroundState()` that returns plain JSON. The fields each rung must expose are listed below. Pascal's brief for each rung states this. A page that does not expose them fails.

### Checks every page must pass (C1 to C8)

- C1. Setup: the checker proved itself on a known-good page before the attempt. If not, the night is a setup failure (R23).
- C2. Loads from local files only, within 10 seconds, and shows no console error or page error.
- C3. No remote inference or remote build/page request leaves the machine, and no file is loaded from an outside site (R9). Permitted R16 open-web research fetches are recorded separately and do not count as page requests. Every dependency is on the approved shelf.
- C4. Written as several files, not one long reply (R20). Output is not cut off. A cut-off is recorded as its own failure kind.
- C5. Draws something visible in a fixed-seed run. The checker distinguishes it from a blank page, which must fail.
- C6. Responds to the mouse: a scripted mouse move or drag changes both the exposed state and the drawn picture.
- C7. Runs under the checker's fake clock without error for 60 seconds of simulated time.
- C8. Stays within the attempt limits (R18, R21) and the memory envelope.

### Rung 0: practice night (R26)

Rung 0 is not scored and does not count as a rung. It must show that the whole loop works. It passes only if all of these hold:

- A trivial multi-file interactive page passes C1 to C8.
- Each deliberate trial ends with the right outcome and a complete record: request timeout, cut-off reply, a memory warning caused by the attempt that stops and counts as a failed attempt, captain-message yield within 2 seconds, external preemption at a protected job boundary, a checker that fails on purpose, and a crashed run (R22).
- A broken checker setup is recorded as a setup failure and the rung's failure count does not change (AE5).
- Measured peak memory is recorded against the envelope, and the report shows where the envelope held or did not.
- A morning report is produced for the run, with a written grade.

No scored rung runs before rung 0 passes.

### Rung 1: Pascal's Triangle (fresh)

Passes C1 to C8 and all of these:

- R1a. The state lists the triangle rows as numbers. The first 8 rows equal the true binomial values (1; 1 1; 1 2 1; and so on).
- R1b. The rendering uses printable ASCII characters only. The state reports the character set used.
- R1c. The shape is a 3D pyramid: the state reports a 3D position for each number, and the positions are not all in one plane.
- R1d. A scripted drag changes the reported rotation, and the drawn picture changes with it.
- R1e. After the drag ends the numbers are still all present and readable. None go missing.

### Rung 2: Port Phillip Bay in a bottle (fresh)

Passes C1 to C8 and all of these:

- R2a. The state reports a bottle, a boat, water, wind and a wake.
- R2b. Moving the mouse changes the reported wind. Two different mouse positions give two different wind values.
- R2c. The boat heels. With wind from one side the heel is non-zero, and with wind from the other side the heel has the opposite sign.
- R2d. The wake grows while the boat moves, and the wake length reaches zero or a fixed limit when it stops.
- R2e. The boat stays inside the bottle for 60 seconds of simulated time under three different wind settings.
- R2f. The water is dithered: the water region of a screenshot has at most 16 distinct colours, and changes between frames.

### Rung 3: The Bay regatta (extends the passed rung 2 page)

The page extends the passed rung 2 artifact, and the record names its parent attempt. It passes C1 to C8 and all of rung 2's conditions again (R2a to R2f), plus the following. The code check is fixed by D7: named physics invariants. The visual check (D11) then looks at screenshots.

Required state: buoys with positions, a race clock, the player boat, the rival boat, and the page's own stated physics parameters (no-go angle, top speed per unit of wind, and so on). The checker reads the page's stated parameters and tests the invariants against them.

Named physics invariants, each tested with the fake clock:

- P1. Bounded: neither boat leaves the playing area during 120 seconds of simulated time, at any wind.
- P2. No free energy: with a steady wind, a boat's speed never exceeds the page's stated top speed for that wind, and no boat gains speed with zero wind.
- P3. Rest: with zero wind, boat speed falls below the page's stated rest threshold within 20 seconds.
- P4. Heel follows wind: heel has the sign of the side the wind comes from, and its size does not fall as wind strength rises.
- P5. No-go zone: a boat pointed inside the page's stated no-go angle makes no net progress into the wind.
- P6. Frame-rate independence: running the same inputs for 20 simulated seconds at 30 and at 60 frames per second ends within 10% of the course length of the same position.
- P7. Repeatable: two runs with the same seed and inputs give the same state.
- P8. Clock: the race clock advances at the simulated rate, never runs backward, and stops when the race finishes.
- P9. Course: there are at least 3 buoys. Rounding them is recorded in order. A boat cannot pass through a buoy, or the page states how contact is handled.
- P10. Rival: the rival boat moves on its own, follows P1 to P5 like the player, and does not occupy the same place as the player boat.

Rung 3 is passed only when the code check and the visual check both pass. The captain no longer judges feel before a pass (D11). Physics beyond the named invariants is checked only as far as the visual check can see it in screenshots.

### Only passed rungs become site candidates

A rung is a site candidate only if both the code check and the visual check passed it. Passing does not make a page public: the captain still approves each page first (D6). Failed attempts and setup failures stay private. No failed page is exported, linked or archived.

---

## Visual check (D11)

The visual check is a second judge beside the code check. It looks at screenshots of the page and can fail an attempt. It exists so that the captain's taste is not embedded in the pass rule.

- **Model.** Local `qwen3-vl:4b` through Ollama, already installed. Screenshots stay on the Mac. No cloud model is used and no exception is allowed. If Qwen3-VL fails calibration, `gemma-4-26b` (the dormant QA profile's model) is tried next, under the same calibration.
- **Authority.** It can fail an attempt. An attempt passes only if the code check and the visual check both pass. It cannot pass an attempt that the code check failed.
- **Calibration first.** The visual check counts only after it passes calibration on the known-good pages and the one-defect broken pages (fixtures in `docs/testing-conventions.md`). The bar:
  - Ingestion controls pass: the model is shown to read the pixels it is given (see the conventions), before any scoring.
  - Every severe visible fault is caught on all repeats.
  - Agreement is high on held-out pages and between repeats.
  Until a model passes, the visual check does not judge anything. A model that fails calibration is not used, and the failure is recorded.
- **When it runs.** For a night attempt, the visual check runs after the builder unloads, one review at a time, inside the 120-minute attempt and the memory envelope. A daytime attempt saves its screenshots and code-check result, then its visual check runs on the next night after that night's builder work, as part of Nightshift's normal night loading. No model is loaded during the daytime attempt. A review takes about 10 minutes including model load and release. Estimates: Qwen3-VL 4B is about 3 GiB stored with a 5 to 9 GiB peak. Gemma 4 26B has a 19 to 23 GiB peak and runs sequentially only. These are estimates until measured at rung 0. The envelope stops it like any other process.
- **Records.** The verdict and findings are recorded separately from the builder's score. They are never fed into Pascal's retry feedback (R12), so Pascal cannot tune its pages to the judge.
- **Not built in P0.** This section is a contract. Building the visual check, its fixtures and its calibration run is P1 or later and needs the captain's decision.

---

## Publishing (D6, S3)

This replaces the earlier wording that the publish safety-check spec's script ban and 2 MB limit "must change before anything goes public". The rule now is:

- It applies to Playground pages only, under `/playground/` on korabeland.github.io (S3). It does not loosen the rules for any other page on that site, and korabeland.com is not the playground's home.
- Page scripts are allowed. The size cap is raised for Playground pages. The new cap is not chosen yet and must be written down, with the captain's approval, before the first page goes public.
- Every dependency is vendored with its licence and version. A page loads nothing at runtime from an outside site.
- The captain approves each page before it goes public, even after both checks pass. The builder has no push or publish ability. A worker prepares a reviewable branch, and the captain's approval is the publish step, because merging to the site's main branch deploys it.
- Before the captain is asked, the exported bundle is reviewed for private content, unsafe code, local-only assets and licence and source details.
- In v1, pages are staged locally only. The live site is not changed.
- Failed attempts stay private (D4). There is no public archive of failures in v1.

---

## Later themes (D5)

Once rung 3 is approved, these may be proposed as rungs. Each still needs the captain's approval before it joins the ladder (R2):

- "Two homes, one globe".
- "Pascal's Nebula in 3D", using only theme names and counts the captain approves, never note contents.
- "The Firstmate's ship".

Not approved: "The cognitive debt tower". Pascal does not propose it.

---

## Edits to the requirements document

To avoid contradiction, these places in `2026-10-23-pascals-playground-requirements.md` now follow this amendment: the Summary, A3, R11, F2, F3, R10, R12, R14, R15, R18, R24, the seed themes, the scope boundaries on publishing, the public home and the safety-check spec, the Success Criteria, the night memory assumption, and the outstanding questions on the 27B model and the night window share. R1 to R9, R11, R13, R16, R17, R19 to R23, R25 to R27 and AE1 to AE5 stand as written, with this amendment adding the daytime and record rules around them.

## Still open

- The size cap for published Playground pages (before the first page goes public).
- Where private records are stored, and the runner's language and test command (P1, not approved).
- The tighter memory envelope, if rung 0 measurements justify one.
- The calibration thresholds for "high" agreement on held-out pages and repeats, set when the fixtures exist (P1, not approved).
- Whether Qwen3-VL passes calibration. If not, Gemma is tried next.
