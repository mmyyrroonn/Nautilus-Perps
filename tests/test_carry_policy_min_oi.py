import sys
from pathlib import Path
from decimal import Decimal
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from carry.config import CarryPolicy

def test_carry_policy_has_min_oi_attribute():
    # Import inside test to avoid import-time side effects
    from carry.config import CarryPolicy

    # Verify the attribute exists
    assert hasattr(CarryPolicy, "min_oi_usd"), "CarryPolicy should have a min_oi_usd field"

    # Verify the default value is Decimal('0')
    default_policy = CarryPolicy.__new__(CarryPolicy)  # bypass __init__ for default check
    # The dataclass default should be Decimal('0')
    assert getattr(default_policy, "min_oi_usd", None) == Decimal("0")
import pytest
from decimal import Decimal
from src.carry.config import CarryPolicy

def test_min_oi_usd_default():
    policy = CarryPolicy()
    assert hasattr(policy, "min_oi_usd")
    assert policy.min_oi_usd == Decimal("0")

def test_min_oi_usd_nonzero():
    policy = CarryPolicy(min_oi_usd=Decimal("1000"))
    assert policy.min_oi_usd == Decimal("1000")
