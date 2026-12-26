"""Pure Bilibili content identity conversion, independent of archiving."""

from __future__ import annotations

import re
from typing import Any

_BV_XOR_CODE = 23442827791579
_BV_MASK_CODE = 2251799813685247
_BV_BASE = 58
_BV_ALPHABET = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"


def base_bvid(video_id: str) -> str:
    """Only strip the part suffix from a full BV identifier."""
    match = re.fullmatch(r"(BV1[A-Za-z0-9]{9})_p[0-9]+", video_id)
    return match[1] if match else video_id


def bv_to_av(bvid: str) -> int | None:
    """Convert a modern Bilibili BV1 string to numeric aid without network."""
    cleaned = base_bvid((bvid or "").strip())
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


def reply_involves_up(reply: dict[str, Any], up_uid: int | None) -> bool:
    action = reply.get("up_action")
    if isinstance(action, dict) and action.get("reply"):
        return True
    if up_uid is None:
        return False

    def by_up(row: Any) -> bool:
        if not isinstance(row, dict):
            return False
        member = row.get("member")
        mid = row.get("mid_str") or (member.get("mid") if isinstance(member, dict) else None) or row.get("mid")
        return str(mid) == str(up_uid)

    return by_up(reply) or any(by_up(sub) for sub in reply.get("replies") or [])
