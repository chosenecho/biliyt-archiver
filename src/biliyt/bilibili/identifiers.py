"""Pure Bilibili content identity conversion, independent of archiving."""

from __future__ import annotations

_BV_XOR_CODE = 23442827791579
_BV_MASK_CODE = 2251799813685247
_BV_BASE = 58
_BV_ALPHABET = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"


def bv_to_av(bvid: str) -> int | None:
    """Convert a modern Bilibili BV1 string to numeric aid without network."""
    cleaned = (bvid or "").strip()
    if len(cleaned) != 12 or not cleaned.startswith("BV1"):
        return None
    chars = list(cleaned)
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    value = 0
    try:
        for char in chars[3:]:
            value = value * _BV_BASE + _BV_ALPHABET.index(char)
    except ValueError:
        return None
    return (value & _BV_MASK_CODE) ^ _BV_XOR_CODE
