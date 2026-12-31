from __future__ import annotations

import re
import unicodedata

_GERMAN = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def slugify(text: str, fallback: str, *, limit: int = 60) -> str:
    """A file or id name in plain letters: "Grüße an José" gives "gruesse-an-jose"."""
    plain = unicodedata.normalize("NFC", text).lower().translate(_GERMAN)
    plain = "".join(c for c in unicodedata.normalize("NFKD", plain) if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:limit].rstrip("-") or fallback
