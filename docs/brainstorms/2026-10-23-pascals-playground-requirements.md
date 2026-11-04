---
date: 2026-10-23
topic: pascals-playground
amended-by: 2026-11-03-pascals-playground-p0-amendment.md
---

# Pascal's Playground: overnight local-model builds

> Amended 2026-11-03: see [the Phase 0 amendment](2026-11-03-pascals-playground-p0-amendment.md). Where the two differ, the amendment wins. Daytime attempts, memory limits, private failed records, publishing and later themes are decided there.

## Summary

Pascal, Korab's Hermes agent, researches, proposes and builds increasingly ambitious projects overnight using only local models, climbing a ladder of builds that Korab approves. The first track is interactive 3D web pages. The first version runs only on Korab's Mac, covers three approved rungs, and reports each night's result in a morning report judged by a checker that is separate from Pascal.

---

## Problem Frame

Korab runs a local-model lab on an M5 Pro with 48 GB of memory: Ollama models up to about 35 billion parameters, the Nightshift overnight scheduler, the Perian experiment monorepo, and Pascal, a Hermes agent with profiles, skills and scheduled jobs. He does not yet know how far these local models can go on open-ended, real build work, as opposed to benchmark questions.

The existing build pipeline in Perian uses frontier models for review, so its results do not show what local models can do on their own. An earlier spec for a nightly public playground page (pascals-playground-publish-gate-spec.md in Google Drive) assumed unattended publishing to the website and blocked all page scripts, which an interactive 3D page cannot work without. Nothing of the playground exists yet: the site repository has no playground pages and the lab repositories have no nightly page builder (verified 2026-10-23).

---

## Actors

- A1. Korab: sets themes and examples, approves proposed builds and new skills, reads the morning report.
- A2. Pascal (build profile): researches, proposes builds, and makes one scored build attempt per night using only local models, plus daytime attempts the captain approves one by one.
- A3. Checker: judges whether a build works, with a code check and a visual check (amendment, D11). Runs outside Pascal and is never the builder.
- A4. Nightshift: schedules the overnight window in which research, building and checking run, alongside the evals night jobs.

---

## Key Flows

- F1. Proposal and approval
  - **Trigger:** Korab adds a theme or example, or a rung is passed and the ladder needs its next step.
  - **Actors:** A1, A2
  - **Steps:** Pascal researches (including what the local AI community has built on similar setups), proposes one or more builds with a stated difficulty, and lists them in the morning report. Korab approves, edits or rejects each.
  - **Outcome:** Only approved builds join the ladder.
  - **Covered by:** R1, R2, R3, R4

- F2. Build attempt
  - **Trigger:** Nightshift admits a night attempt and an approved rung is waiting, or Korab approves a single daytime attempt (20 minutes at most).
  - **Actors:** A2, A3, A4
  - **Steps:** Pascal takes the current rung's brief, builds from the approved shelf only, and hands in the result. The checker opens it and judges it. The result is recorded and summarised in the morning report.
  - **Outcome:** The rung is passed, or its failure count goes up by one.
  - **Covered by:** R6, R7, R8, R9, R10, R11, R13

- F3. Failure and retry
  - **Trigger:** The checker fails a rung.
  - **Actors:** A2, A3, A1
  - **Steps:** The next attempt retries the same rung, and Pascal is given the previous attempt's errors. After three failed attempts the climb pauses.
  - **Outcome:** Either a later attempt passes, or Korab decides what to do with the paused rung (rewrite it, split it, or retry).
  - **Covered by:** R11, R12

---

## Requirements

**Ladder and research**
- R1. Korab guides with themes and examples. Pascal turns them into proposed builds and states how each one is harder than the last rung.
- R2. A proposed build joins the ladder only after Korab approves it. Pascal never chooses its own difficulty unapproved.
- R3. Each rung is marked either "fresh" (built from scratch) or "build on last" (extends the last working build).
- R4. Pascal researches potential builds itself, including what the local AI community has built on hardware like Korab's, and notes the hardware each example ran on. Research runs alongside the 3D track so that candidates for the next track are ready when the 3D climb pauses.
- R5. The first track is interactive 3D web pages. The first version covers three approved 3D rungs, in order.
  - Rung 1 (fresh): "Pascal's Triangle", a 3D pyramid of glowing numbers rendered in ASCII characters that the viewer rotates with the mouse.
  - Rung 2 (fresh): "Port Phillip Bay in a bottle", a sailboat on dithered water inside a glass bottle. The mouse sets the wind, and the boat heels and leaves a wake.
  - Rung 3 (build on last, which is rung 2): "The Bay regatta", adding buoys, a race clock and a rival boat steered by Pascal, with real physics.

**Building**
- R6. Only local models build, research and check. Cloud-hosted models, even ones listed in Ollama, are excluded.
- R7. Pascal builds from a dedicated build profile that starts from Pascal's existing, unused coder profile and uses Qwen 3.6 with its coding settings.
- R8. The build profile has a fixed skill set that Korab approves: a compact Three.js skill (MengTo's, imported after a full read), agent-browser, writing-plans, web-research, grounded-citations, last30days, creative-ideation, and a new "playground rules" skill carrying the house rules. Pascal may suggest new skills but cannot write or change skills in this profile.
- R9. Builds use only libraries and assets on an approved shelf held on the Mac. Nothing in a build loads from an outside website, and code is never taken from research pages.
- R10. At most one night attempt per night, made by Pascal alone, with no per-run approval. Daytime attempts are allowed only with Korab's approval for each run (amendment, Run times). A team of helper agents is a later step, added when Pascal alone hits its ceiling.

**Judging and reporting**
- R11. A checker that runs outside Pascal judges each attempt. For 3D pages, "works" means the page loads, draws something visible, responds to the mouse, and shows no errors. A local visual check on screenshots must also pass; an attempt passes only if both do (amendment, D11). A daytime attempt saves its screenshots and code-check result for the next night, and remains "awaiting visual check", neither passed nor failed, until that verdict is recorded. Each future track defines its own checker.
- R12. When a rung fails, the next attempt retries it with the previous errors given to Pascal. After three failed attempts on one rung, the climb pauses until Korab acts.
- R13. Each night produces a short morning report: what was attempted, which model, pass or fail and why, the failure count on the rung, new proposals waiting for approval, and any suggested skills.
- R14. Every attempt, passed or failed, is kept privately with its brief, result, checker verdict and written grade, so the climb's history can be reviewed later. The full record contract is in the amendment.

**Running and safety**
- R15. Night attempts run as Nightshift jobs inside the night window, sharing it with the evals jobs, and never displace a captain job. A daytime attempt starts only with Korab's approval for that run, lasts 20 minutes at most, and never runs in a window reserved for protected scheduled jobs. Nothing else starts outside these two paths.
- R16. Research reads the open web and is treated as untrusted. Research and building are separate steps.
- R17. Changes to Pascal (the build profile, skills and scheduled jobs) ship through Pascal's setup repository, and each live change needs Korab's go-ahead.

**Run safeguards**
- R18. Every model request has a reply length cap and is cancelled when its time limit runs out. Each attempt also has a hard limit on total elapsed time, not only a limit on inactivity: 120 minutes for a night attempt, 20 minutes for a daytime attempt.
- R19. Pascal builds in small steps and never sends one large request. Within a night it never sends the same request twice. A retry within a night must change its input.
- R20. Pages are written as several files, not as one long reply. A reply cut off by its length cap is recorded by the checker as a cut-off failure, separate from other failure reasons.
- R21. Each attempt has enforced limits on total elapsed time, total tool calls and reply length. Before an attempt starts, the job confirms that the Mac is on mains power and will stay awake for the attempt's full time limit.
- R22. Every attempt writes a result record, including daytime attempts and runs that crash or stop early, so no attempt is silent. The full record contract is in the Phase 0 amendment.
- R23. The checker checks its own setup before Pascal starts. A broken checker or other setup fault is recorded as a setup failure. A setup failure does not count toward a rung's three failed attempts.
- R24. The build job declares its peak memory use so Nightshift can admit it. It never runs at the same time as a 35B evals job. The memory envelope is a 4 GiB reserve plus 4 GiB for browser and tools plus 6 GiB for model growth (amendment, Memory envelope).
- R25. Each attempt keeps its full conversation and request log. This extends R14.
- R26. A practice night, called rung 0, runs a trivial brief before rung 1. It proves that scheduling, limits, checker and morning report work end to end. It does not count as a rung.
- R27. Playground nights are graded with a written report, as eval nights are. Any new way Pascal gets stuck becomes a new limit or checker rule, added through Pascal's setup repository with Korab's go-ahead (R17).

---

## Seed themes and inspiration

The style inspiration is the Uncommon Web field guide (https://webdev.teknium.io/, by Teknium). It covers dithering, ASCII and braille graphics, shaders, physics, retro OS styles and sound. The guide loads nothing from outside sites, which matches the approved shelf. Pascal's research should record the licence and version of each library it finds, as the guide does.

Later themes for Pascal's proposals, available once rung 3 is approved. Korab still approves each one before it becomes a rung (R2).

- "Two homes, one globe": a dithered globe with an arc between Melbourne and Washington, D.C.
- "Pascal's Nebula in 3D": a fly-through sequel to the existing site post. It uses only theme names and counts that Korab approves, never note contents.
- "The Firstmate's ship": a small 3D ship with Pascal and worker agents as crew on deck.

Not approved (2026-11-03): "The cognitive debt tower", a physics block tower based on Korab's post. Pascal does not propose it.

---

## Acceptance Examples

- AE1. **Covers R2.** Pascal proposes a "physics sandbox" rung. Korab has not approved it. The next night, Pascal works on the current approved rung, not the proposal.
- AE2. **Covers R11, R12.** The rung 2 page loads but draws a blank canvas. The checker fails it. The next night Pascal retries rung 2 with the blank-canvas finding in its brief. After the third failure the climb pauses and the morning report says so.
- AE3. **Covers R9, R16.** During research Pascal reads a page with a snippet that loads a library from an outside website. The build that night uses only the shelf copy of that library, and the checker would fail any build that loads from outside.
- AE4. **Covers R8.** Pascal finds that a shader skill would help. The morning report lists it as a suggestion, and the skill is not used until Korab approves adding it to the profile.
- AE5. **Covers R23, R12.** The checker finds its own setup broken before Pascal starts. The night is recorded as a setup failure, not a failed attempt. The rung still has all three attempts left, and the next night runs the same rung.

---

## Success Criteria

- Three approved 3D rungs are attempted on Korab's Mac, each with a checker verdict, a written grade and a morning report. Night attempts need no manual intervention. Each daytime attempt needs Korab's approval.
- Korab can read, from the morning reports alone, how far Pascal got, where it failed, and why.
- The climb's record is good enough to compare later variations (a different model such as the 27B Qwen, or a helper-agent team) on the same rungs.
- A planner can build this from this document without inventing who approves what, what "works" means for a 3D page, or when the climb pauses.

---

## Scope Boundaries

- When the playground goes public, its home is korabeland.github.io. Korab's brand strategy names it the experimental playground. korabeland.com stays the job-application front door and is not the playground's home.
- Publishing anywhere public. Playground pages go under `/playground/` on korabeland.github.io, staged locally only in v1, with the captain approving each page. Playground pages may use scripts and a raised size cap, with every dependency vendored; this applies to Playground pages only (amendment, Publishing).
- A public archive of failed attempts. Failed attempts stay private, and only passed rungs become site candidates.
- Pascal coordinating a team of helper agents.
- Racing two pipelines on the same rung.
- Perian's existing build pipeline, which uses frontier models for review.
- Pascal writing or improving its own skills.
- Tracks after 3D web pages (chosen later from Pascal's research and Korab's approval).

---

## Key Decisions

- Escalating difficulty is the measure: the point where Pascal starts failing is the capability result.
- Korab approves every rung, so difficulty stays honest even though Pascal proposes.
- Local only, three rungs first, to prove the loop before any public surface.
- Pascal alone before a team, so results stay easy to attribute.
- An approved shelf rather than open fetching, so nothing loads from outside and each library is reviewed once.
- A fixed skill set, so changes in results come from the model and the brief, not from Pascal rewriting its own skills.
- The "coding" Qwen tags on this Mac are the same Qwen 3.6 model with steadier sampling settings, not a separately trained coder (verified 2026-10-23). The models also read images, so Pascal can screenshot its own page.

---

## Dependencies / Assumptions

- Pascal's unused coder, qa and research profiles exist (verified 2026-10-23); whether they still match current Hermes and model settings is unverified.
- Assumption: Hermes can switch off automatic skill writing for a single profile. If it cannot, any new skill is blocked from use until Korab approves it.
- Assumption: Pascal has working web search for research. Not yet verified.
- Assumption: Pascal can complete a multi-step build unattended overnight. Rung 1 tests this.
- Night memory: Nightshift unloads Pascal's daytime 35B model at 22:00. Building must fit the night window alongside the evals jobs on a 48 GB machine. Daytime attempts use the resident 35B and 9B models and never swap them during the pilot.
- Untested: no source benchmarks specific skills against local Qwen models. The skill set follows general small-model guidance: a short skill list, each skill under about 5,000 tokens, worked examples over long references.

---

## Outstanding Questions

### Deferred to Planning

- [Affects R13] Where the morning report appears: inside the existing Nightshift digest or as its own note.
- [Affects R11] How the checker runs a 3D page and judges "draws something visible" and "responds to the mouse" without a person watching. [Needs research]
- [Affects R9] The first contents of the approved shelf: which Three.js version, and which free 3D assets.
- [Resolved 2026-11-03, R7] The resident 35B and 9B models are used through the pilot; the 27B is not used.
- [Affects R15] How much of the night window the playground gets alongside evals. Nightshift admission decides each night.
- [Affects R11] Whether the checker starts from Pascal's qa profile while still running outside the builder.
