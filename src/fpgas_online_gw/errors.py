"""The faults of the gateway itself."""


class GatewayError(Exception):
    """The gateway cannot do what was asked; the message, one line, says why."""


class ConfigError(GatewayError):
    """A file or a setting of the gateway is missing or wrong. The service does not start with one."""
