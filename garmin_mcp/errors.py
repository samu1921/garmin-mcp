"""Domain errors. Messages are user-facing (shown to Claude as tool errors) and must never
contain secrets, tokens or health data. Frozen contract - see CONTRACTS.md."""

from __future__ import annotations


class GarminMCPError(Exception):
    """Base class for all expected, user-facing errors."""

    default_message = "Unexpected Garmin MCP error."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)

    @property
    def message(self) -> str:
        return str(self.args[0]) if self.args else self.default_message


class GarminAuthError(GarminMCPError):
    """Stored Garmin tokens are missing, expired or rejected - a local re-login is needed."""

    default_message = (
        "Garmin authentication failed - re-login needed: run scripts/garmin_login.py "
        "locally and copy the token file to the server."
    )


class GarminRateLimitError(GarminMCPError):
    """Garmin answered HTTP 429 even after retries with backoff."""

    default_message = "Garmin Connect rate limit reached (HTTP 429). Please try again later."


class GarminUnavailableError(GarminMCPError):
    """Garmin Connect could not be reached or returned a server/connection error."""

    default_message = "Garmin Connect is currently unavailable. Please try again later."


class GarminNotFoundError(GarminMCPError):
    """The requested resource (e.g. an activity id) does not exist."""

    default_message = "The requested Garmin resource was not found."


class InvalidRangeError(GarminMCPError, ValueError):
    """Invalid date / date range / parameter supplied by the caller."""

    default_message = "Invalid date or date range."


class WorkoutRejectedError(GarminMCPError, ValueError):
    """A workout or write request violates a server-side guardrail."""

    default_message = "The workout was rejected."


class GarminWriteError(GarminMCPError):
    """Garmin refused a write, or its outcome is unknown (writes are never repeated blindly)."""

    default_message = (
        "Garmin did not confirm the write, it may or may not have been applied. Check the "
        "calendar (list_planned_workouts) or the workout list in Garmin Connect before "
        "trying again."
    )
