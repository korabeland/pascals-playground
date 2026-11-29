# P3: frozen shelf and independent browser checker

P3 stages the approved shelf, eight compact instruction texts, a deterministic checker and a local page template. It enables no model transport, live Pascal profile, queue submission or publication. P4's offline tenant and reports remain separate. P5's later live route is documented in [p5-live.md](p5-live.md); P6 and P7 remain outside this guide.

## Shelf and builder boundary

`playground/shelf/three/` contains exactly the approved Three.js 0.180.0 module, core, package metadata and original MIT notice. The module imports its sibling core. No other page dependency or downloaded asset is included. The original small sailing fixture uses force, drag and fixed timesteps, without a physics dependency.

`playground/shelf/manifest.json` records every file hash and each compact skill's version, source and licence attribution. The eight exposed names are threejs, agent-browser, writing-plans, web-research, grounded-citations, last30days, creative-ideation and playground-safety. The MengTo adaptation includes its pinned source and MIT notice. These are frozen instruction texts, not installed skill packages or permission to run upstream scripts.

`Shelf` verifies the anchored manifest, all file hashes and absence of symlinks or extra files. `FileTools` can receive that shelf and expose it under the logical `.shelf/` prefix for reads and listing. Writes stay inside a separate attempt workspace. Creation, deletion, symlinks, shell, installation and skill-management operations are unavailable. The kernel policy also denies shelf writes when application checks are bypassed. Tests use a disposable shelf copy for those denial probes.

The P2 Pascal snapshot stays frozen and mock-only. P3 does not change a live Pascal profile or install the eight texts into Hermes. A later approved builder can supply `Shelf.instructions()` as context and bind `Shelf.hashes()` into its immutable attempt specification. This does not expose checker instructions or verdict controls to that builder.

## Host and preflight

The checker uses existing local playwright-core 1.62.1 and Chromium Headless Shell 151.0.7922.34 from cache revision 1234. Its host lock records every regular file hash in both distributions and the existing Node executable hash. Chromium's `LICENSE.headless_shell` contains its BSD notice and third-party notices. Playwright's Apache notice and bundled notices are included in the inventory. None of this checker tooling is a page resource.

The caller supplies an explicit host configuration with absolute `node`, `playwright` and `chromium` paths. The checker installs or downloads nothing. An absent, changed or incompatible host produces setup failure. Browser tests require this local host. GitHub-hosted Mac CI runs the ordinary non-browser safety suite and explicitly skips the browser group when that host is not configured. The existing Nightshift checkout compatibility proof keeps its separate opt-in requirement. CI green alone does not establish browser coverage.

Before the runner reserves an attempt, `BrowserChecker.setup()` renders a trusted known-good Three.js scene and proves WebGL readiness. Each candidate round repeats this proof in a fresh context. Candidates cannot supply the preflight scene, change the checker, edit the shelf or choose a verdict.

## Independent rounds and private evidence

`BrowserChecker` receives the private Records store, attempt identifier, rung, attempt bundle, host and optional passed rung 2 parent. The runner binds its guard and durable event writer. While Node works, the runner continues sampling its limits and priority. A guard stop cancels the browser and keeps its original outcome, rather than turning a memory stop into a checker setup error.

The checker snapshots the candidate's complete HTML, CSS, JavaScript and JSON files into its private round. It serves the snapshot and only the pinned shelf through intercepted local URLs. Other requests are blocked and recorded. Workers, service workers, WebSocket requests, WebRTC, WebTransport and popups are denied. Content policy also blocks outside resources. Research is not a page capability and is not supplied by this checker.

The viewport is 1024 by 768, pixel ratio one and seed 42. Native browser time is controlled. The page's explicit simulation clock advances in fixed steps; native timer coverage also advances for 60 seconds, rendering after every tick on every rung so delayed drawing failures are observable alongside delayed errors and requests. Sailing-specific state and rendering checks remain limited to sailing rungs. Each paired pointer and control replay advances native browser time by 250 ms, then page simulation by 1.25 seconds before reading state and pixels. At least 1% foreground pixels are required, and pointer input must change state and at least 0.1% of pixels. Load timeout is ten real seconds.

Every round writes `results.json` under the private Records root. It records checks, exact findings, host identity, resource hashes, browser memory observations and up to three 512 by 384 PNG screenshots. Screenshots identify their source page, seed and content hash. A host failure can produce no screenshot; it still produces a machine-readable result. Preflight-only rounds save the trusted readiness picture. Attempt records retain the final round reference, hash, findings, screenshot descriptors and bundle hashes. P4's terminal report carries that checker summary.

A guardian owns each detached browser group and exits that group when its Node controller disappears. The supervisor also keeps private ownership receipts and a cancellation marker. Cleanup verifies the receipt's unique token before acting on a process group. It never kills an arbitrary browser or a user's Chrome. Normal shutdown, controller cancellation, controller crash and a runner memory stop are tested.

## Rendered evidence and physics

Rung 1 independently calculates all eight binomial rows. Stable glyph identifiers bind values to actual DOM text, numeric 3D transforms and bounds. The checker requires non-coplanar positions, drag rotation, retained values, nonoverlapping in-viewport bounds and foreground pixels in every glyph crop after dragging. It reads numeric computed transforms directly, avoiding rounded CSS matrix strings. The approved positional tolerance remains one millionth of course length; the original CSS rounding regression and a deliberately lying transform discriminate.

Rung 2 requires the reported entities, visible bottle and hull evidence, changed wind, opposite heel signs, growing and settling wake, whole-hull bounds and an isolated animated water capture with at most sixteen raw RGB colours. The checker isolates the ordinary water canvas through its own CSS and keeps the same raster path. It never asks the page to substitute a capture material. The wake deadline is twenty simulated seconds.

Rung 3 binds a passed rung 2 attempt and its exact bundle hash. The child retains the original parent files under `parent/`. The checker verifies those hashes and the private parent certificate before testing the extension. There is no silent parent substitution.

P1 tests both hulls at 1/60-second steps for 120 seconds under 73 settings: zero wind and 24 headings at strengths 0.25, 0.5 and one. It also replays boundary and maximum-steering cases. This is sampled coverage, not proof for every continuous wind.

P2 to P10 check measured displacement against velocity and speed caps, rest, heel strength, literal moving-start no-go behavior, 30/60-frame agreement, exact seeded replay, clock rate and finish freeze, ordered buoy regions, solid buoy contact and rival motion and hull separation. Contact checks inspect each swept movement segment, including relative hull motion, and include a grazing collision whose sampled endpoints are both outside the buoy. Parameters remain frozen. The no-go angle is 45 degrees, maximum-wind speed is 0.05 course lengths per second and the rest threshold is 0.001 course lengths per second. Positive crosswind travel prevents a stationary simulation from passing vacuously.

These instrumented checks do not prove arbitrary canvas text recognition, artistic quality, a bottle's semantic identity or complete physical realism. No human feel gate or model vision gate is added.

## Calibration and local verification

Known-good multifile fixtures live under `tests/fixtures/known-good/`. Each broken fixture records its rung, a single defect and its exact expected finding under `tests/fixtures/broken/`. The calibration materializer applies one precise edit to a known-good fixture. It refuses an ambiguous edit before running the browser. This keeps copied pages from drifting independently.

The suite includes the seven mandatory defects, delayed errors and requests, every rung condition, P1 to P10, lying state, missing glyphs, seventeen-colour water, skipped buoys, a static rival and hull overlap. Some physics defects necessarily violate another invariant too. Calibration can target the named rule directly, while the ordinary attempt verdict always runs the complete rung. A targeted calibration result cannot become an attempt pass.

`practice_report` collects the eight unscored runner interruption trials, their terminal outcomes and grades, cancellation timing and browser resource evidence into a private morning report. The existing P4 report remains the owner of each attempt summary. Synthetic practice trials do not certify a real model's memory envelope or authorize scored admission.

Run the full local suite with explicit existing paths, for example:

```sh
PLAYGROUND_BROWSER_CONFIG=/absolute/private/host.json ./scripts/test
```

The host JSON supplies the three absolute executable/package paths described above. `PLAYGROUND_PROOF_ROOT` optionally retains calibration evidence in an explicit private scratch folder. Without the browser configuration, tests report that the approved local host is required. To run the optional P4 compatibility proof as well, set `PLAYGROUND_NIGHTSHIFT_CHECKOUT` to an existing Nightshift checkout; all its configured state remains synthetic.

`templates/playground/page/` is a runnable local rung 0 starter. It is not a site export or a published page. Mapping the shelf into the future `/playground/` route, choosing the publication size cap and approving each public page remain later work.

## Page measurement interface

The page exposes `playgroundState()` as plain JSON and a separate `playgroundTest` clock/input interface. `reset` accepts the seed and requested wind, boat positions, headings and initial speeds. The checker verifies that requested controls were applied. `advance` advances fixed simulation steps and can defer drawing. `render` draws the current values. Sailing pages also provide wind and steering controls and a controlled heading for the rival. These controls are page measurement hooks, not host tools.

Rung 2 reports `boats.player`, wind, wake, bottle, water and the fixed playing boundary. It does not need a rival or course parameters. Rung 3 adds `boats.rival`, ordered buoys, race state and frozen parameters. The coordinate convention uses metres, positive y as north and heading zero as north. A boat's position and heel bind to actual numeric rendered transforms. The DOM measurement layout maps x to `512 + 3*x` pixels and y to `384 - 3*y` pixels. Hull elements must remain visible and within the rendered bottle bounds. The playing boundary is an axis-aligned rectangle, and each hull and solid buoy has a positive circular collision radius. These are the v1 instrumentation conventions; arbitrary uninstrumented renderers are not accepted by this route.

Rung 1 uses stable `data-glyph` elements and local 3D transforms for its reported positions. The checker compares all three numeric components, original values, bounds and actual foreground crops. Native monospace fonts keep the fixture independent of downloaded assets.

The course replay computes collision-free paths from the page's frozen buoy and boundary geometry. It independently detects entry and exit around each ordered buoy region. It does not depend on the original fixture's straight course or its starting coordinates. A separate curved-course fixture checks this distinction. The collision and crossing probes also select their input geometry independently. The reported region uses the buoy radius, hull radius and a four-metre rounding band. This finite route sampler does not prove navigability for every possible course layout.

Seeded replay compares canonical simulation state, excluding the reserved `wallClock` metadata field. The race `clock` remains part of the required comparison. Wind coverage records the actual settings and step counts, rather than only a declared sample count. Invalid bundles are page failures, with the preflight reference preserved. A page whose state never returns hits the real checker deadline and fails; it cannot turn that timeout into a free setup failure.
