"""Pure statistics helpers — no I/O, easy to reason about / test in isolation."""
from dataclasses import dataclass
from statistics import median, pstdev
from typing import Sequence


@dataclass
class TierStats:
    count: int
    median: float
    q1: float
    q3: float
    iqr: float
    stdev_inside_iqr: float  # raw stdev of the values inside [Q1, Q3] — used for anchor_margin only
    anchor_margin: float     # margin for min/max padding ONLY — unchanged mechanism, independent of
                             # whatever method decides the outlier fence below
    core_size: int           # how many of the tier's files ended up in the "normal" core
    grow_iterations: int      # how many recompute passes the core-growing took to settle
    low_bound: float   # outlier fence — values below this are outliers
    high_bound: float  # outlier fence — values above this are outliers
    inlier_min: float  # smallest non-outlier value
    inlier_max: float  # largest non-outlier value
    inlier_mean: float


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolation quantile (matches numpy's default 'linear' method)."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


DEFAULT_MIN_MARGIN_FRACTION = 0.05  # never treat less than ~5% of the tier's
                                     # median as normal variation, regardless of
                                     # how tightly clustered the "core" files
                                     # happen to be


def grow_outlier_core(s: Sequence[float]) -> tuple[int, int, int]:
    """User-designed alternative to a fixed-formula fence: start from the
    standard Q1/Q3 core, then repeatedly absorb the next file on either edge
    into the core as long as the GAP to it is smaller than a threshold built
    from that core:

      1. core_stdev = stdev of the core's values
      2. gaps = the differences between each consecutive pair of core values
      3. gap_deviation = mean(|gap - core_stdev|) across those gaps — how much
         the core's own internal spacing typically deviates from its stdev
      4. threshold = core_stdev + gap_deviation

    Each full pass over both edges uses one fixed threshold; if either edge
    moved, recompute the threshold from the newly expanded core and do
    another pass. Stops when a pass absorbs nothing.

    `s` must already be sorted. Returns (lo, hi, iterations) — inclusive
    indices into `s` delimiting the final core.

    This has a nice emergent property: denser pools (more samples packed into
    the same range) naturally have smaller gaps between adjacent sorted
    values, so the same absorb-threshold ends up pulling in more of the
    surrounding density automatically — it doesn't need an explicit
    sample-size-dependent formula the way e.g. Chauvenet's criterion does.
    """
    n = len(s)
    if n < 2:
        return 0, n - 1, 0

    q1 = _quantile(s, 0.25)
    q3 = _quantile(s, 0.75)
    lo = next((i for i, v in enumerate(s) if v >= q1), 0)
    hi = next((i for i in range(n - 1, -1, -1) if s[i] <= q3), n - 1)
    if lo > hi:
        lo, hi = 0, n - 1

    iterations = 0
    max_iterations = n + 2  # safety cap — every real iteration grows the core by >=1, so this can't loop forever
    while iterations < max_iterations:
        iterations += 1
        core = s[lo:hi + 1]
        if len(core) < 2:
            break
        core_stdev = pstdev(core)
        gaps = [core[i + 1] - core[i] for i in range(len(core) - 1)]
        gap_deviation = sum(abs(g - core_stdev) for g in gaps) / len(gaps)
        threshold = core_stdev + gap_deviation

        moved = False
        while lo > 0 and (s[lo] - s[lo - 1]) < threshold:
            lo -= 1
            moved = True
        while hi < n - 1 and (s[hi + 1] - s[hi]) < threshold:
            hi += 1
            moved = True

        if not moved:
            break

    return lo, hi, iterations


def compute_tier_stats(
    values: Sequence[float], stdev_multiplier: float = 1.0, min_margin_fraction: float = DEFAULT_MIN_MARGIN_FRACTION,
) -> TierStats | None:
    """The outlier fence is determined by growing a "core" outward from Q1/Q3
    (see grow_outlier_core) — a file counts as normal once it's absorbed into
    that core, and an outlier otherwise.

    Separately, min/max anchoring uses its own margin (stdev_multiplier x the
    plain [Q1,Q3] core's stdev, floored at min_margin_fraction x the median) —
    kept deliberately independent of the fence above, so whatever the fence
    decides doesn't also change how much padding gets added to the min/max.
    """
    if not values:
        return None
    s = sorted(values)
    q1 = _quantile(s, 0.25)
    q3 = _quantile(s, 0.75)
    iqr = q3 - q1
    med = median(s)
    plain_core = [v for v in s if q1 <= v <= q3]
    if len(plain_core) >= 2:
        stdev_inside_iqr = pstdev(plain_core)
    else:
        # Too few points land inside [Q1, Q3] (happens with very small or very
        # spiky samples) for a meaningful "core" spread — fall back to the
        # spread of the whole tier rather than a degenerate near-zero margin.
        stdev_inside_iqr = pstdev(s) if len(s) >= 2 else 0.0

    anchor_margin = max(stdev_multiplier * stdev_inside_iqr, stdev_multiplier * min_margin_fraction * med)

    lo, hi, grow_iterations = grow_outlier_core(s)
    low_bound = s[lo]
    high_bound = s[hi]

    inliers = [v for v in s if low_bound <= v <= high_bound] or s
    return TierStats(
        count=len(s),
        median=med,
        q1=q1,
        q3=q3,
        iqr=iqr,
        stdev_inside_iqr=stdev_inside_iqr,
        anchor_margin=anchor_margin,
        core_size=hi - lo + 1,
        grow_iterations=grow_iterations,
        low_bound=low_bound,
        high_bound=high_bound,
        inlier_min=min(inliers),
        inlier_max=max(inliers),
        inlier_mean=sum(inliers) / len(inliers),
    )


def small_sample_leniency(sample_count: int, min_sample_size: int, full_confidence_n: int | None = None) -> float:
    """A handful of files gives a much noisier picture of "normal" than dozens
    do — a small core stdev from a few points can flag things as outliers (and
    pull in the min/max margin) far more aggressively than the same spread
    would with 20+ points. This returns a leniency multiplier: 2.0x right at
    the configured minimum sample size, tapering down to 1.0x (no extra
    leniency) by the time a tier has 5x that many samples.

    Callers are expected to skip tiers below min_sample_size entirely — this
    only covers the range from min_sample_size up to full_confidence_n.
    """
    full_confidence_n = full_confidence_n or (min_sample_size * 5)
    if sample_count >= full_confidence_n:
        return 1.0
    span = max(full_confidence_n - min_sample_size, 1)
    frac = (sample_count - min_sample_size) / span
    frac = min(max(frac, 0.0), 1.0)
    return 2.0 - frac  # 2.0x at min_sample_size -> 1.0x at full_confidence_n


def find_outliers(values_with_ref: Sequence[tuple[float, object]], stats: TierStats):
    """values_with_ref: list of (value, ref_object). Returns the ref_objects whose value
    falls outside the fences."""
    return [ref for val, ref in values_with_ref if val < stats.low_bound or val > stats.high_bound]


def resolve_inlier_values(
    values_with_ref: Sequence[tuple[float, object]], stats: TierStats, is_dismissed,
) -> list[float]:
    """The values fed into the final quality-definition calc (min/max/preferred)
    — same as the fence-based inliers EXCEPT a file that was flagged as an
    outlier but has since been dismissed is pulled back in. Dismiss means
    "keep this fully in the pool", including letting it define the max/min/
    preferred directly, not just "stop flagging it" while still silently
    excluding its value from everything downstream.
    """
    included = [v for v, ref in values_with_ref if stats.low_bound <= v <= stats.high_bound or is_dismissed(ref)]
    return included or [v for v, _ in values_with_ref]


def anchored_min_max(inlier_min: float, inlier_max: float, margin: float, buffer_pct: float) -> tuple[float, float]:
    """Anchors the final min/max to the tier's own observed extremes among
    considered files — scan-eligible inliers plus anything dismissed back into
    the pool — padded by the same margin used for the outlier fence (so the two
    can never drift out of sync). The configured buffer % is still applied on
    top.
    """
    anchored_max = inlier_max + margin
    anchored_min = max(0.0, inlier_min - margin)
    new_max = anchored_max * (1 + buffer_pct / 100)
    new_min = max(0.0, anchored_min * (1 - buffer_pct / 100))
    return round(new_min, 1), round(new_max, 1)
