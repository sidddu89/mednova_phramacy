"""Lightweight logging helper for auth-service (avoids colliding with stdlib 'logging' name)."""
import logging
from typing import Any


def setup_logging(service_name: str) -> None:
    """Configure root logger for simple structured logs."""
    fmt = "%(asctime)s %(levelname)s %(name)s %(message)s"
    logging.basicConfig(level=logging.INFO, format=fmt)
    # Optionally add service_name to root logger formatter via a filter
    root = logging.getLogger()
    root.setLevel(logging.INFO)


class StructuredLogger:
    def __init__(self, name: str):
        self._logger = logging.getLogger(name)

    def _log(self, level: int, msg: str, **kwargs: Any) -> None:
        if kwargs:
            # Pass arbitrary context via `extra` so it becomes part of LogRecord
            try:
                self._logger.log(level, msg, extra=kwargs)
            except TypeError:
                # Fallback: attach context to message
                self._logger.log(level, f"{msg} | {kwargs}")
        else:
            self._logger.log(level, msg)

    def info(self, msg: str, **kwargs: Any) -> None:
        self._log(logging.INFO, msg, **kwargs)

    def warning(self, msg: str, **kwargs: Any) -> None:
        self._log(logging.WARNING, msg, **kwargs)

    def error(self, msg: str, **kwargs: Any) -> None:
        self._log(logging.ERROR, msg, **kwargs)

    def debug(self, msg: str, **kwargs: Any) -> None:
        self._log(logging.DEBUG, msg, **kwargs)

    def exception(self, msg: str, **kwargs: Any) -> None:
        # exception logs with stack info
        if kwargs:
            try:
                self._logger.exception(msg, extra=kwargs)
            except TypeError:
                self._logger.exception(f"{msg} | {kwargs}")
        else:
            self._logger.exception(msg)


def get_logger(name: str) -> StructuredLogger:
    return StructuredLogger(name)
