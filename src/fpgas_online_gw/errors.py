"""The faults of the gateway itself."""


class GatewayError(Exception):
    """The gateway cannot do what was asked; the message, one line, says why."""


class ConfigError(GatewayError):
    """A file or a setting of the gateway is missing or wrong. The service does not start with one."""


class BusyError(GatewayError):
    """The gateway cannot do it now; the same request may work in a few seconds."""


class RefusedError(GatewayError):
    """This port is not to be switched, or not with this token."""


class HeldError(GatewayError):
    """The port was switched a moment ago, or is being switched. `wait`: the seconds until it may be again."""

    def __init__(self, message, wait):
        super().__init__(message)
        self.wait = wait


class NotConfirmedError(GatewayError):
    """The switch did not confirm what was asked: it may or may not have done it."""


class UnderWayError(GatewayError):
    """What was asked goes on, but nobody waits for it any longer."""


class UploadError(GatewayError):
    """A file did not get to its board. `status` is the HTTP status; `fault` says in one word what went wrong, for a
    caller that has its own words for it."""

    def __init__(self, status, fault, message):
        super().__init__(message)
        self.status = status
        self.fault = fault
