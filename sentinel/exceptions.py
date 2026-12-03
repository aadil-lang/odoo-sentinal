"""Domain exceptions for OdooSentinel."""


class OdooSentinelError(Exception):
    """Base exception for all OdooSentinel errors."""


class OdooConnectionError(OdooSentinelError):
    """Raised when connecting to or communicating with Odoo fails."""


class OdooAuthenticationError(OdooSentinelError):
    """Raised when Odoo XML-RPC authentication fails."""


class OdooNotFoundError(OdooSentinelError):
    """Raised when a requested Odoo record cannot be found."""


class OdooRPCError(OdooSentinelError):
    """Raised when Odoo returns an XML-RPC fault or unexpected payload."""


class OdooReadOnlyViolationError(OdooSentinelError):
    """Raised if a write or mutating RPC method is attempted on the read-only client."""
