"""Client library and command line interface for HCL Verse."""

from .cli import VerseClient
from .no_das import NoDasVerseClient

__all__ = ["VerseClient", "NoDasVerseClient"]
__version__ = "0.1.0"
