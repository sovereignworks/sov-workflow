def prioritize(requests: list[dict], now: int) -> list[tuple[dict, int]]:
    """Pair reconciled requests with whole minutes of age in digest order."""
    if isinstance(now, bool) or not isinstance(now, int):
        raise TypeError("now must be an integer timestamp")

    kinds = ("production", "access", "spend", "scope")
    ordered = sorted(requests, key=lambda row: (kinds.index(row["kind"]), row["updated"], row["id"]))
    return [(row.copy(), max(0, (now - row["updated"]) // 60)) for row in ordered]
