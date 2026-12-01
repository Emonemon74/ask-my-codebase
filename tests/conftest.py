import sys
from pathlib import Path

# The evaluation scripts live in eval/ (not a package); make them importable from tests.
sys.path.insert(0, str(Path(__file__).parent.parent / "eval"))
