"""Stand-in for a pilot arm: start a private gateway on the fake Hermes, report it, then wait to be killed."""

import json
import os
import sys
import time
from pathlib import Path

from playground.pascal.builders import select_builder_profile
from playground.pascal.profile import Profile
from playground.private_gateway import HermesRuntime, PrivateGateway

profile = select_builder_profile(Profile(Path(sys.argv[2])), "dflash2-27b")
gateway = PrivateGateway(
    HermesRuntime(sys.argv[1]), profile, model_endpoint="http://127.0.0.1:9", lease_seconds=300
)
gateway.prepare()
gateway.start()
worker = os.fork() if "fork" in sys.argv[3:] else 0  # a forked worker keeps the guard's pipe open
if worker == 0 and "fork" in sys.argv[3:]:
    time.sleep(600)
    sys.exit()
print(
    json.dumps(
        {
            "pid": gateway.pid,
            "port": gateway.port,
            "root": str(gateway.root),
            "guard": gateway.last_event["guard"],
            "worker": worker,
        }
    ),
    flush=True,
)
time.sleep(600)
