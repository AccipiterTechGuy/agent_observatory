"""Cross-platform process management for :mod:`suitectl`.

The public API is intentionally small.  The launcher and tests use
``load_config`` plus ``SuiteManager``; OS-specific detach and tree termination
live behind the backend returned by ``suite_control.platform.make_process_backend``
(the ONE dispatch point — see ``suite_control/platform/__init__.py``).
"""

from .config import SuiteConfig, load_config
from .manager import SuiteManager

__all__ = ["SuiteConfig", "SuiteManager", "load_config"]
