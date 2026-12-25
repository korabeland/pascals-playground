# Pascal's Playground

Overnight build experiments made by Pascal, a Hermes agent, using only local models.

Pascal researches and proposes builds. Each approved build becomes a rung on a ladder of increasingly hard challenges. Attempts run inside Nightshift's window with captain work always first, and daytime attempts need Korab's approval each time. The live P5 builder gets one attempt of at most 120 minutes per night, or one diagnostician pilot task's three 40-minute arms; [its contract](docs/p5-live.md) owns the live limits. A checker that runs separately from Pascal judges whether the result works. The point where Pascal starts failing is the measure of what the local models can do.

The first track is interactive 3D web pages, run locally only.

## Status

Phase 1 implements the runner and its safety rails. Phase 2 connects the frozen Pascal adapter to a loopback mock gateway and mock model. Stage 5 adds an authenticated Hermes gateway route for admitted rung-zero night attempts. The route uses the explicit frozen profile and is refused during the day or without tenant admission. Daytime inference stays disabled. There is no publishing path.

Phase 3 adds the frozen Three.js shelf, eight compact read-only skills, an independent local browser checker and a staged page template. Browser checks use an explicitly configured existing local host, with private screenshots and JSON results. GitHub-hosted CI runs the non-browser suite; browser coverage requires the approved local host. The contracts and proof limits are in [docs/checker-p3.md](docs/checker-p3.md).

Phase 4 adds a Nightshift tenant, private terminal reports and an optional Playground-only evals CSV. Stage 5 adds a live builder route restricted to rung-zero night work admitted by that tenant, plus explicit submission through Nightshift's own command at Playground priority. It uses the named Hermes `playground` profile and fails closed if the live API exposes tools outside the frozen profile. Tests use fake gateway and submit endpoints only. See [the P5 live path](docs/p5-live.md) for its contract and proof limits.

Phase 4R adds the review loop. A local reviewer, in its own fresh conversation, coaches the builder inside an attempt with a plain-words diagnosis and one next step; the deterministic checker stays the only pass/fail gate. It adds solo baselines, reviewer calibration against P3's broken fixtures and scoring that keeps each arm and reviewer model apart. Live Ollama access is restricted to admitted reviewer calibration nights, with a lab cancellation canary required on the first night. The contract and proof limits are in [docs/review-p4r.md](docs/review-p4r.md). The two commands lab runs for that night, and their job examples, are described in [docs/reviewer-live-calibration.md](docs/reviewer-live-calibration.md).

The untrained diagnostician pilot runs three arms per task on the review loop and the live 27B builder route: the first draft alone, one repair from the checker's report, and one repair from a 9B reviewer's note. The 27B and the 9B are never loaded together. `pilot-jobs` renders and submits the three night jobs, and `score` reports each arm's first-repair pass rate. `pilot-jobs` can load its settings from a file and include it in each job. See [docs/diagnostician-pilot.md](docs/diagnostician-pilot.md) for the live rehearsal status and pilot contract.

Each pilot arm starts its own private Hermes gateway, serving only the Runs API, because Pascal's own gateway is shut down overnight; see [docs/private-gateway.md](docs/private-gateway.md). Check an arm's first Hermes call during the day, with no model and no change to Pascal, using `python3 -m playground check-pilot-first-run --arm solo`.

Check a pilot arm's admission against a saved occupancy snapshot during the day with `python3 -m playground check-pilot-admission --snapshot tests/fixtures/nightshift-2026-12-08-2201.json --arm full`. The command exercises Playground's admission rules with fixed resource readings and makes no live Nightshift or model calls; it prints `admitted` or the blocking unit.

The contracts are `docs/brainstorms/2026-10-23-pascals-playground-requirements.md` and `docs/brainstorms/2026-11-03-pascals-playground-p0-amendment.md`. Their phase-approval statements describe the earlier document-only stage. The runner and remaining live integration boundaries are described in [docs/runner.md](docs/runner.md). The staged wiring and its proof limits are described in [docs/pascal-p2.md](docs/pascal-p2.md).

## Verification

On macOS, run `./scripts/test` from this folder. It runs the complete offline suite, including real kernel sandbox probes. It needs Python 3.11 or later and pytest 9.0.3. The script uses `PLAYGROUND_PYTHON` when set, then a project `.venv`, then the existing Miniforge interpreter on this Mac, then `python3`. It never installs dependencies. Development dependencies are declared in `pyproject.toml`.

Run `ruff check playground tests` and `ruff format --check playground tests` for lint and formatting. Test details are in [docs/testing-conventions.md](docs/testing-conventions.md).

## Recovery

Run `python3 -m playground recover --records /absolute/private/scratch/records` to finish abandoned records. The finalizer leaves active attempts alone. The runner documentation explains the record location reserved for later live use; P1 does not create that location.

## Related repositories

- `pascal-setup` holds Pascal's profiles and skills, including the build profile this project uses.
- `nightshift` schedules the overnight window the builds run in.
