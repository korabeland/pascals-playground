"""Explicit staging and wiring. No service is installed or started by import."""

from .activity import Activity, Monitor, PriorityHost
from .gateway import Gateway
from .profile import Profile


class StagedIntegration:
    def __init__(self, source, destination, host, mock_endpoint, mock_identity):
        self.profile = Profile(source).stage(destination)
        self.activity = Activity()
        self.gateway = Gateway(
            self.profile, self.activity, mock_endpoint, mock_identity
        )
        self.host = PriorityHost(host, self.activity)
        self.monitor = Monitor(self.activity)

    def start_activity_monitor(self):
        # Call only in the parent supervisor; Activity is shared with its worker.
        self.monitor.start()

    def before_human_turn(self, dispatch, *args, **kwargs):
        return self.activity.before_human_turn(dispatch, *args, **kwargs)

    def close(self):
        self.activity.unavailable()
        released = self.gateway.close()
        self.monitor.close()
        return released
