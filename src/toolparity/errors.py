"""Errors that stop a run. Failed checks are results, not exceptions."""


class ParityError(Exception):
    """Base class for errors shown to the user without a traceback."""


class ConfigError(ParityError):
    """The configuration or a recording cannot be used."""


class TargetError(ParityError):
    """The application under test cannot be reached or did not answer usefully."""


class RefusedError(TargetError):
    """The application answered, but this caller may not have what was asked for."""
