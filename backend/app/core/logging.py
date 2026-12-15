from __future__ import annotations

import logging
import sys


class SafeFormatter(logging.Formatter):
    def formatException(self, exc_info):
        # SDK errors and SQL tracebacks may contain URLs, inputs or credentials.
        return exc_info[0].__name__


def configure_logging(level: str = "INFO") -> None:
    """Configure structured, secret-free application logging."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(SafeFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        handlers=[handler],
        force=True,
    )
    logging.getLogger("uvicorn.error").handlers = [handler]
    logging.getLogger("uvicorn.error").propagate = False
    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
