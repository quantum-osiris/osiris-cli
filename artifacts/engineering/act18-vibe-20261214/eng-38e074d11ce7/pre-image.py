def percentile(values, pct):
    """Return the pct-th percentile (0..100) of values using nearest-rank."""
    ordered = sorted(values)
    if not ordered:
        raise ValueError("empty input")
    rank = int(pct / 100 * len(ordered))
    return ordered[rank]
