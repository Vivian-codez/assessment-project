"""Shared utilities for computing rubric total marks and criterion max points."""

from typing import Any, Iterable, Optional


def get_criterion_max_points(crit: Any) -> float:
    """Resolve the maximum points for a single rubric criterion (ORM object or dict)."""
    if isinstance(crit, dict):
        mp = crit.get("max_points")
        ms = crit.get("max_score") if crit.get("max_score") is not None else crit.get("max")
        levels = crit.get("levels") or crit.get("tiers") or []
    else:
        mp = getattr(crit, "max_points", None)
        ms = getattr(crit, "max_score", None)
        levels = getattr(crit, "levels", None) or []

    level_max = 0.0
    if isinstance(levels, list) and levels:
        pts_list = []
        for lvl in levels:
            if isinstance(lvl, dict):
                val = lvl.get("points")
            else:
                val = getattr(lvl, "points", None)
            if val is not None:
                try:
                    pts_list.append(float(val))
                except (TypeError, ValueError):
                    pass
        if pts_list:
            level_max = max(pts_list)

    if mp is not None and float(mp) > 0:
        return float(mp)
    if ms is not None and float(ms) > 0:
        return float(ms)
    if level_max > 0:
        return level_max
    return 0.0


def compute_rubric_total_marks(
    rubric: Any = None,
    criteria: Optional[Iterable[Any]] = None,
    fallback_max_score: Optional[float] = None,
) -> Optional[float]:
    """Compute total marks strictly from rubric criteria and rubric totals, avoiding blind 100 fallback."""
    crit_list = list(criteria) if criteria is not None else []
    if not crit_list and rubric is not None:
        if isinstance(rubric, dict):
            crit_list = list(rubric.get("criteria") or [])
        else:
            crit_list = list(getattr(rubric, "criteria", None) or [])

    criteria_sum = sum(get_criterion_max_points(c) for c in crit_list) if crit_list else 0.0

    explicit_total = None
    if rubric is not None:
        if isinstance(rubric, dict):
            tm = rubric.get("total_marks")
            tms = rubric.get("total_max_score")
        else:
            tm = getattr(rubric, "total_marks", None)
            tms = getattr(rubric, "total_max_score", None)
        if tm is not None and float(tm) > 0:
            explicit_total = float(tm)
        elif tms is not None and float(tms) > 0:
            explicit_total = float(tms)

    # Prefer explicit criteria sum whenever criteria define positive points and
    # either no explicit total exists or the explicit total was an unadjusted 100.0 default.
    if criteria_sum > 0:
        if explicit_total is None or (explicit_total == 100.0 and criteria_sum != 100.0):
            return round(criteria_sum, 2)
        return round(explicit_total, 2)

    if explicit_total is not None:
        return round(explicit_total, 2)

    if fallback_max_score is not None and float(fallback_max_score) > 0:
        return round(float(fallback_max_score), 2)

    return None
