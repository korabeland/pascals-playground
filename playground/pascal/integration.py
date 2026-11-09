"""Explicit staging and wiring. No service is installed or started by import."""

from .activity import Activity, Monitor, PriorityHost
from .gateway import Gateway, HermesGateway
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

    @classmethod
    def hermes_night(cls, source, destination, host, endpoint, api_key):
        """Build the P5 live adapter from explicit inputs; perform no API call."""
        self = cls.__new__(cls)
        self.profile = Profile(source).stage(destination)
        self.activity = Activity()
        self.gateway = HermesGateway(self.profile, self.activity, endpoint, api_key)
        self.host = PriorityHost(host, self.activity)
        self.monitor = Monitor(self.activity)
        return self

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
