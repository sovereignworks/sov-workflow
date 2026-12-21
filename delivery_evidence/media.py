from collections.abc import Mapping


def media_gaps(checks: Mapping[str, object]) -> list[str]:
    """List media checks lacking literal True evidence without authorizing release."""
    names = ("auth", "traversal", "manifest", "ranges", "memory")
    return [name for name in names if checks.get(name) is not True]
