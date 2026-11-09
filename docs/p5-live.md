# P5 live path

P5 adds two explicit live boundaries. The builder uses the authenticated Hermes
API server at `/p/playground/v1/runs`. Nightshift submission renders the
validated `[job]` table and invokes `python3 -m nightshift.submit` with the
explicit Nightshift config. Both paths require a rung-zero night attempt that
the tenant prepared. The attempt still passes the runner's live admission checks
before every model request.

The Hermes URL must use loopback and the named `playground` profile. The caller
supplies that profile's API key; no Hermes home, `.env` file or credential store
is read. Before a run, the adapter checks the v0.23 capabilities and reads the
profile's toolset and skill lists. It refuses any enabled toolset with tools and
any skill list other than the single frozen `playground-safety` skill. It sends
the frozen profile's model, provider, thinking setting and instructions. The
completed run must report the requested provider and model.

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
returns `stopping`, not proof of completion. The adapter polls for a terminal
status and records cancellation as unproven if it does not arrive within two
seconds.

Nightshift jobs declare a peak of at most 30 GiB and priority `playground`.
Submission uses a temporary TOML file in the private Records directory, passes
an explicit Nightshift checkout and config, and removes the file afterward.
Tests inject fake API and submit boundaries. They never call Hermes, Ollama or
the live Nightshift queue.
