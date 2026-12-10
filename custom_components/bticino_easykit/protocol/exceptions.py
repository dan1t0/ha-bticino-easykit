"""Exceptions raised by the BTicino protocol implementation."""

from __future__ import annotations


class BticinoError(Exception):
    """Base class for all BTicino protocol errors."""


class BticinoAuthError(BticinoError):
    """The OAuth tokens are missing, expired or were revoked."""


class BticinoConnectionError(BticinoError):
    """The service could not be reached."""


class BticinoTimeoutError(BticinoError):
    """The service did not answer in time."""


class BticinoApiError(BticinoError):
    """The REST API answered with an error or something unexpected."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        """Initialize the error with the HTTP status when there is one."""
        super().__init__(message)
        self.status = status


class BticinoSipError(BticinoError):
    """A SIP request failed."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        """Initialize the error with the SIP status code when there is one."""
        super().__init__(message)
        self.status = status


class BticinoVideoError(BticinoError):
    """A video call could not be established or produced no usable image."""
