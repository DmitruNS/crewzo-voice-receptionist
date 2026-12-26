"""Nearest-rank percentiles: p90 is the smallest value that is not less than 90% of the sample."""
import math


def pct(vals, p):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    return v[max(0, math.ceil(p / 100 * len(v)) - 1)]
