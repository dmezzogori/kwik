"""
Application runners package for kwik framework.

This package contains application entry points and server runners
(uvicorn, gunicorn) for the kwik web framework.
"""

from __future__ import annotations

from kwik.applications.run import run

from .kwik import Kwik

__all__ = ["Kwik", "run"]
