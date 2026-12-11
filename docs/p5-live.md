# P5 live path

P5 adds explicit live boundaries. The builder uses the authenticated Hermes
API server at `/p/playground/v1/runs`. Nightshift submission renders the
validated `[job]` table and invokes `python3 -m nightshift.submit` with the
explicit Nightshift config. Both paths require a rung-zero night attempt that
the tenant prepared. The attempt still passes the runner's live admission checks
before every model request.

The admitted Hermes path uses the builder-only driver. It applies the builder's
read and write replies through Playground's confined page tools, then runs the
deterministic checker once. It does not start a reviewer conversation. The
diagnostician pilot uses the same route with the review loop instead: up to
one repair round, and in its full arm a 9B reviewer that is never loaded with
the builder. A night holds either one P5 attempt or one pilot task's three
arms. See [diagnostician-pilot.md](diagnostician-pilot.md).

The Hermes URL must use loopback and the named `playground` profile. The caller
supplies that profile's API key; no Hermes home, `.env` file or credential store
is read. The diagnostician pilot supplies both itself: each arm starts a private
Hermes gateway for its own length, as [private-gateway.md](private-gateway.md)
describes, so Pascal's nightly gateway shutdown cannot refuse its first call.
Before a run, the adapter checks the v0.23 capabilities and reads the
profile's toolset and skill lists. It refuses any enabled toolset with tools and
any skill list other than the single frozen `playground-safety` skill. It sends
the frozen profile's model, provider, thinking setting and instructions. The
completed run must report the actual served provider and model.

The live builder can select either the frozen Pascal identity `pascal-35b`
(`qwen3.6-35b-a3b`) or `dflash2-27b`
(`qwen3.8:27b-dflash2-nvfp4-64k`). The latter uses the same frozen Playground
instructions, safety skill, provider, and thinking setting. Selection changes
the profile identity and resolved model digest, so the attempt approval binds
the chosen builder. The stored cohort includes builder identity. The 35B
identity keeps its existing profile hash and request settings.

A pilot arm's private gateway is staged from the frozen profile with the
selected 27B as its model, so no Hermes profile has to be prepared for it. Other
callers of this route still need a named Hermes profile that can serve the
selected model, which this change does not create or edit.

The v0.23 request accepts `model_options.max_tokens` without applying it to
agent construction. The adapter therefore rejects replies whose reported token
usage exceeds the local cap after generation; this is not an upstream token cap.

Hermes API runs execute with the selected profile's capabilities. The system
prompt is not a security boundary. The profile-specific key and capability
checks are required because Hermes documents that its API server can expose the
agent's full toolset, including terminal commands. Memory remains a profile
setting and is not reported by the API capability endpoint. Lab must confirm
the named profile was built from the frozen profile before the first live run.

Hermes v0.23 centralizes conversation ownership in its gateway. The adapter uses
a fresh API-owned session for every request and never attaches to Pascal's CLI,
TUI or cron conversation. The `/v1/runs` create, status and stop endpoints are
also documented in v0.22, so this change does not rely on a new endpoint. Stop
returns `stopping`, not proof of completion. An `interrupted` status also does
not prove release. The adapter records cancellation as unproven unless a
completed, failed, or cancelled status arrives within two seconds. If creation
returns no run ID, the attempt records unknown ownership and blocks later live
attempts until release is proven.

Nightshift jobs declare a 30 GiB builder peak and priority `playground`. The
attempt record keeps that tenant peak separate from the 10 GiB own-process limit
used by the deterministic checker.
Submission uses a temporary TOML file in the private Records directory, passes
an explicit Nightshift checkout and config, and removes the file afterward.
For live reviewer calibration limits and proof requirements, see the
[P4R reviewer contract](review-p4r.md#live-ollama-calibration).

Tests inject fake API and submit boundaries. They never call Hermes, Ollama or
the live Nightshift queue.
