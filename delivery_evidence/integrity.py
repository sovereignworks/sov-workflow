import re
import unicodedata
from collections.abc import Mapping, Sequence
from itertools import zip_longest


def _normalize(paragraph: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", paragraph)).strip()


def integrity(master: Sequence[str], outputs: Mapping[str, Sequence[str]]) -> dict[str, int | None]:
    """Return each output's first differing paragraph index, or None for a match."""
    if not master:
        raise ValueError("master must contain at least one paragraph")
    if not outputs:
        raise ValueError("outputs must contain at least one output")

    reference = [_normalize(paragraph) for paragraph in master]
    result = {}
    for name, paragraphs in outputs.items():
        pairs = zip_longest(reference, map(_normalize, paragraphs))
        result[name] = next((i for i, (a, b) in enumerate(pairs) if a != b), None)
    return result
