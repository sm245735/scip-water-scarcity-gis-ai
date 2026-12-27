import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "src"))

from recovery.cwa_quality_audit import OFFICIAL_CODES, raw_kind
from recovery.recover import number


def test_raw_kind_distinguishes_numeric_and_non_float_tokens():
    assert raw_kind("1.25") == "float"
    assert raw_kind("-3.2") == "float"  # legitimate temperature remains numeric syntax
    assert raw_kind("*8.9") == "non_float"
    assert raw_kind("T") == "non_float"
    assert raw_kind("X") == "non_float"
    assert raw_kind("/") == "non_float"
    assert raw_kind(None) == "not_provided"


def test_official_codes_are_not_silently_normal_observations():
    for token in ("-9.8", "-999.1", "-9.6", "-999.6", "-9.5", "-9.7", "None"):
        assert token in OFFICIAL_CODES
    assert number("-9.8", "pp01") == (None, "sentinel:-9.8")
    assert number("-9.8", "tx01") == (-9.8, "numeric")
    for token in ("-999.1", "-9.6", "-999.6", "-9.5", "-99.5", "-999.5", "-9999.5", "-9995", "-9.7", "-99.7", "-999.7", "-9999.7", "-9997"):
        assert number(token, "pp01")[0] is None
