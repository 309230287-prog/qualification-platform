from dataclasses import dataclass


@dataclass(frozen=True)
class AppError(Exception):
    """A safe, user-facing application error."""

    code: str
    message: str
    status_code: int
