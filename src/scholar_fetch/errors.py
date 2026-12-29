"""Shared error types with stable CLI semantics."""


class ScholarFetchError(Exception):
    """Base class for expected, user-facing failures."""


class ConfigError(ScholarFetchError, ValueError):
    """The local configuration or a profile is invalid."""


class AuthenticationRequired(ScholarFetchError):
    """The current network channel requires campus authentication."""


class AuthStateError(ScholarFetchError):
    """A campus provider could not determine or complete authentication."""


class ChecksumMismatch(ScholarFetchError, ValueError):
    """Downloaded content did not match its expected digest."""


class OutputConflict(ScholarFetchError, FileExistsError):
    """A destination exists with different content."""


class UnsupportedPlatform(ScholarFetchError):
    """The current platform is outside the documented support matrix."""
