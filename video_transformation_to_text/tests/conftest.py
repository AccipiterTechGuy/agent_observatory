"""Pytest bootstrap.

Insert the project root on sys.path so `import vtt.xxx` works WITHOUT requiring an
editable install — robust for both local dev and CI (where the workflow does install
the package, but tests should not depend on that to import the source modules).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
