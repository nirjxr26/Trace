"""Bundle error hierarchy."""

from trace_core.core.errors import ApplicationError


class BundleError(ApplicationError):
    """Base exception for bundle failures."""


class BundleFormatError(BundleError):
    """Raised when a bundle or legacy export is structurally invalid."""


class BundleIntegrityError(BundleError):
    """Raised when a bundle hash, signature, or size does not verify."""


class BundleUnsupportedError(BundleError):
    """Raised when a bundle uses an unknown profile, kind, or version."""
