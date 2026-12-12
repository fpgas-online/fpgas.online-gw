"""The faults of the gateway itself."""


class GatewayError(Exception):
    """The gateway cannot do what was asked; the message, one line, says why."""


class ConfigError(GatewayError):
    """A file or a setting of the gateway is missing or wrong. The service does not start with one."""


class BusyError(GatewayError):
    """The gateway cannot do it now; the same request may work in a few seconds."""
