"""Plans one day: allowed recipes and complements, then the solver."""

from __future__ import annotations

import random

from .catalog import Catalog, Recipe
from .complements import allowed_complements
from .preferences import ExclusionRules, FoodPreferences, compile_rules
from .solver import Candidate, DayRequest, DayResult, diagnose_day, solve_day
from .targets import Targets


def default_score(recipe: Recipe, prefs: FoodPreferences, rng: random.Random) -> float:
    """Taste score used until the chef agent scores the recipes."""
    score = 6.0 + rng.uniform(-1.2, 1.2)
    if prefs.countries and recipe.country in prefs.countries:
        score += 1.5
    if recipe.time_active <= 15:
        score += 0.3
    return max(0.0, min(10.0, score))


def build_candidates(
    rules: ExclusionRules,
    prefs: FoodPreferences,
    catalog: Catalog,
    scores: dict[str, float] | None = None,
    seed: int = 0,
) -> list[Candidate]:
    rng = random.Random(seed)
    scores = scores or {}
    candidates = []
    for recipe in sorted(catalog.recipes.values(), key=lambda rec: rec.id):
        if rules.recipe_reason(recipe, catalog):
            continue
        neutral = default_score(recipe, prefs, rng)
        candidates.append(Candidate(recipe, scores.get(recipe.id, neutral)))
    return candidates


def plan_day(
    targets: Targets,
    prefs: FoodPreferences,
    catalog: Catalog,
    *,
    day: int = 0,
    seed: int = 0,
    scores: dict[str, float] | None = None,
    relax: frozenset[str] = frozenset(),
    time_limit: float = 2.0,
    workers: int = 8,
    deterministic: bool = False,
) -> DayResult:
    """Plans one day, or explains which rule to relax when there is none."""
    rules = compile_rules(prefs, catalog)
    request = DayRequest(
        targets=targets.macros,
        prefs=prefs,
        candidates=build_candidates(rules, prefs, catalog, scores, seed),
        complements=allowed_complements(rules, catalog),
        day=day,
        fiber_target=float(targets.fiber),
        relax=relax,
        time_limit=time_limit,
        workers=workers,
        deterministic=deterministic,
    )
    result = solve_day(request, catalog)
    if result.status == "infeasible":
        result.diagnosis += diagnose_day(request, catalog)
    return result
