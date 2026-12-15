"""CDEK sandbox integration."""

from ._base import CdekError
from .client import CdekClient

__all__ = ["CdekClient", "CdekError"]
