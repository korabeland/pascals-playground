# Pascal's Playground

Overnight build experiments made by Pascal, a Hermes agent, using only local models.

Pascal researches and proposes builds. Each approved build becomes a rung on a ladder of increasingly hard challenges. Pascal makes at most one attempt per night at the current rung, and daytime attempts need Korab's approval each time. A checker that runs separately from Pascal judges whether the result works. The point where Pascal starts failing is the measure of what the local models can do.

The first track is interactive 3D web pages, run locally only.

## Status

Phase 1 implements the runner and its safety rails, using fake services only. The captain authorized P1 and P2 on 2026-11-04; this branch contains P1 only. Nothing installs, schedules or connects to Pascal, Hermes, Ollama or Nightshift. No model is loaded or called. There is no page builder, browser checker, visual checker or publishing path.

The contracts are `docs/brainstorms/2026-10-23-pascals-playground-requirements.md` and `docs/brainstorms/2026-11-03-pascals-playground-p0-amendment.md`. Their phase-approval statements describe the earlier document-only stage. The P1 implementation and remaining integration boundaries are described in [docs/runner.md](docs/runner.md).

## Verification

On macOS, run `./scripts/test` from this folder. It runs the complete offline suite, including real kernel sandbox probes. It needs Python 3.11 or later and pytest 9.0.2. The script uses `PLAYGROUND_PYTHON` when set, then a project `.venv`, then the existing Miniforge interpreter on this Mac, then `python3`. It never installs dependencies. Development dependencies are declared in `pyproject.toml`.

Run `ruff check playground tests` and `ruff format --check playground tests` for lint and formatting. Test details are in [docs/testing-conventions.md](docs/testing-conventions.md).

## Offline demonstration

Run `python3 -m playground demo --records /absolute/private/scratch/records` with a private directory outside this repository. The demonstration uses synthetic inputs, fake approval and fake services. A passed demonstration means the P1 service checks passed; it does not pass a rung or judge a page.

Run `python3 -m playground recover --records /absolute/private/scratch/records` to finish abandoned records. The finalizer leaves active attempts alone. The runner documentation explains the record location reserved for later live use; P1 does not create that location.

## Related repositories

- `pascal-setup` holds Pascal's profiles and skills, including the build profile this project uses.
- `nightshift` schedules the overnight window the builds run in.
