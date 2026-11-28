"""Plans the meals of one day with the OR-Tools CP-SAT solver."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field, replace

from ortools.sat.python import cp_model

from .catalog import SLOT_LABELS, Catalog, Recipe
from .portions import Variant, recipe_variants, select_variants
from .preferences import FoodPreferences

SOLVER_VERSION = "cpsat-day-1"

# CP-SAT only works with integers, so nutrients are stored in tenths.
SCALE = 10
MACROS = ("kcal", "protein", "fat", "carbs")

DAILY_TOLERANCE = {
    "kcal": (0.95, 1.05),
    "protein": (0.90, 1.15),
    "fat": (0.80, 1.15),
    "carbs": (0.88, 1.12),
}
RELAXED_TOLERANCE = {
    "kcal": (0.92, 1.08),
    "protein": (0.80, 1.25),
    "fat": (0.65, 1.25),
    "carbs": (0.78, 1.25),
}
MEAL_TOLERANCE = (0.85, 1.15)
RELAXED_MEAL_TOLERANCE = (0.70, 1.30)

MAX_COMPLEMENTS = {"breakfast": 2, "lunch": 1, "dinner": 1, "snack": 1}
VARIANT_LIMIT = 8
WEEKDAY_COUNT = 5

# Costs of the objective, only the ratios matter.
WEIGHTS = {
    "macros": 1000,
    "taste": 15,
    "country": 50,
    "complement": 70,
    "portion": 6,
    "fiber": 4,
}

# These models are small: a heavy presolve costs more than it saves.
FAST_PARAMETERS = {
    "max_presolve_iterations": 1,
    "cp_model_probing_level": 0,
    "symmetry_level": 0,
    "find_big_linear_overlap": False,
}

# Rules diagnose_day relaxes, in this order.
RELAXATIONS = {
    "meal_energy": "La répartition de l'énergie entre les repas est trop stricte pour ces recettes.",
    "macros": "Les cibles de protéines, lipides ou glucides sont difficiles à tenir avec les recettes autorisées.",
    "countries": "Les cuisines choisies offrent trop peu de plats compatibles.",
    "time": "Le temps de préparation choisi exclut trop de recettes.",
    "more_meals": "L'objectif d'énergie est élevé pour ce nombre de repas : une collation de plus aide.",
}

STATUS = {
    cp_model.OPTIMAL: "optimal",
    cp_model.FEASIBLE: "feasible",
    cp_model.INFEASIBLE: "infeasible",
    cp_model.MODEL_INVALID: "invalid",
    cp_model.UNKNOWN: "unknown",
}


@dataclass(frozen=True)
class Candidate:
    """A recipe the person may eat, with a taste score from 0 to 10."""

    recipe: Recipe
    score: float = 6.0


@dataclass(frozen=True)
class Complement:
    """A simple food (fruit, yogurt...) the solver can add to a meal, per unit."""

    id: str
    label: str
    ingredient: str
    grams: float
    slots: tuple[str, ...]
    max_units: int
    nutrients: dict = field(compare=False)


@dataclass
class MealChoice:
    day: int
    position: int
    slot: str
    recipe_id: str
    variant: Variant
    complements: list[tuple[str, int]] = field(default_factory=list)


@dataclass
class DayRequest:
    targets: dict
    prefs: FoodPreferences
    candidates: list[Candidate]
    complements: list[Complement]
    day: int = 0
    fiber_target: float = 0.0
    relax: frozenset[str] = frozenset()
    time_limit: float = 2.0
    workers: int = 8
    deterministic: bool = False
    optimize: bool = True


@dataclass
class DayResult:
    status: str
    meals: list[MealChoice] = field(default_factory=list)
    objective: float | None = None
    wall_time: float = 0.0
    model_size: dict = field(default_factory=dict)
    diagnosis: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in ("optimal", "feasible")


def is_weekend(day: int) -> bool:
    return day >= WEEKDAY_COUNT


def time_budget(prefs: FoodPreferences, day: int) -> int:
    return prefs.minutes_weekend if is_weekend(day) else prefs.minutes_weekday


def weekly_caps(
    prefs: FoodPreferences, catalog: Catalog
) -> list[tuple[frozenset[str], int]]:
    """Ingredients limited by a caution (tuna when pregnant) and their meal limit."""
    caps = []
    for code in sorted(prefs.cautions):
        cap = catalog.ontology["cautions"][code].get("weekly_max")
        if cap:
            caps.append((frozenset(cap["ingredients"]), int(cap["meals"])))
    return caps


_variants_cache: dict[tuple[str, str], list[Variant]] = {}


def _variants(recipe: Recipe, catalog: Catalog) -> list[Variant]:
    # Variants only depend on the catalogue, so they are computed once per version.
    key = (catalog.version, recipe.id)
    if key not in _variants_cache:
        _variants_cache[key] = recipe_variants(recipe, catalog)
    return _variants_cache[key]


def _fits(recipe: Recipe, slot: str, minutes: int | None, countries: set) -> bool:
    if slot not in recipe.slots:
        return False
    if minutes is not None and recipe.time_active > minutes:
        return False
    # The chosen cuisines are mandatory for lunch and dinner only.
    is_main = slot in ("lunch", "dinner")
    return not (countries and is_main and recipe.country not in countries)


def _impossible(code: str, slot: str, message: str, started: float) -> DayResult:
    finding = {"code": code, "slot": slot, "message": message, "solves": False}
    elapsed = time.monotonic() - started
    return DayResult("infeasible", wall_time=elapsed, diagnosis=[finding])


def _weighted(terms: list) -> cp_model.LinearExprT:
    variables = [var for var, _ in terms]
    coefficients = [coef for _, coef in terms]
    return cp_model.LinearExpr.weighted_sum(variables, coefficients)


def solve_day(request: DayRequest, catalog: Catalog) -> DayResult:
    started = time.monotonic()
    prefs, relax, candidates = request.prefs, request.relax, request.candidates
    targets = {key: float(request.targets[key]) for key in MACROS}
    day_tol = RELAXED_TOLERANCE if "macros" in relax else DAILY_TOLERANCE
    meal_tol = RELAXED_MEAL_TOLERANCE if "meal_energy" in relax else MEAL_TOLERANCE
    minutes = None if "time" in relax else time_budget(prefs, request.day)
    countries = set() if "countries" in relax else set(prefs.countries)

    model = cp_model.CpModel()
    costs = []
    picks = {}
    portions = {}
    extras: dict[int, list] = {}
    day_terms: dict[str, list] = {key: [] for key in MACROS}
    fiber_terms = []

    for position, (slot, share) in enumerate(zip(prefs.slots, prefs.shares)):
        label = SLOT_LABELS[slot]
        is_main = slot in ("lunch", "dinner")
        max_extras = MAX_COMPLEMENTS[slot]
        energy = targets["kcal"] * share
        complements = [c for c in request.complements if slot in c.slots]

        # Complements can fill part of the meal, so smaller portions are allowed.
        extra_kcal = [c.nutrients["kcal"] * c.max_units for c in complements]
        room = sum(sorted(extra_kcal, reverse=True)[:max_extras])
        low = max(energy * 0.4, energy * meal_tol[0] - room)
        high = energy * meal_tol[1]

        pool = [c for c in candidates if _fits(c.recipe, slot, minutes, countries)]
        if not pool:
            message = f"Aucune recette compatible pour le repas « {label} »."
            return _impossible("empty_slot", slot, message, started)

        meal_terms: dict[str, list] = {key: [] for key in MACROS}
        variant_values: dict[str, list] = {key: [] for key in MACROS}
        extra_values: dict[str, list] = {key: [] for key in MACROS}
        choices = []
        for candidate in pool:
            recipe = candidate.recipe
            all_variants = _variants(recipe, catalog)
            variants = select_variants(all_variants, low, high, VARIANT_LIMIT)
            if not variants:
                continue
            pick = model.new_bool_var(f"pick_{position}_{recipe.id}")
            picks[(position, recipe.id)] = pick
            choices.append(pick)
            options = []
            for index, variant in enumerate(variants):
                var = model.new_bool_var(f"portion_{position}_{recipe.id}_{index}")
                options.append((var, variant))
                drift = round(variant.naturalness * 10)
                costs.append((var, WEIGHTS["portion"] * drift))
                for key in MACROS:
                    value = round(getattr(variant, key) * SCALE)
                    meal_terms[key].append((var, value))
                    variant_values[key].append(value)
                if request.fiber_target and variant.fiber:
                    fiber_terms.append((var, round(variant.fiber * SCALE)))
            portions[(position, recipe.id)] = options
            # One portion for the chosen dish, none for the others.
            model.add(sum(var for var, _ in options) == pick)

            penalty = round(WEIGHTS["taste"] * (10 - candidate.score))
            if countries and not is_main and recipe.country not in countries:
                penalty += WEIGHTS["country"]
            costs.append((pick, penalty))

        if not choices:
            message = f"Aucune portion ne convient à l'énergie prévue pour le repas « {label} »."
            return _impossible("no_portion", slot, message, started)
        model.add_exactly_one(choices)

        units = []
        extras[position] = []
        for complement in complements:
            name = f"extra_{position}_{complement.id}"
            var = model.new_int_var(0, complement.max_units, name)
            extras[position].append((var, complement))
            units.append(var)
            costs.append((var, WEIGHTS["complement"]))
            for key in MACROS:
                value = round(complement.nutrients[key] * SCALE)
                meal_terms[key].append((var, value))
                extra_values[key].append(value * complement.max_units)
            if request.fiber_target and complement.nutrients.get("fiber"):
                fiber_terms.append((var, round(complement.nutrients["fiber"] * SCALE)))
        if units:
            model.add(sum(units) <= max_extras)

        # One total per meal and macro keeps the daily constraints small.
        for key in MACROS:
            richest = sum(sorted(extra_values[key], reverse=True)[:max_extras])
            lowest = min(variant_values[key])
            highest = max(variant_values[key]) + richest
            total = model.new_int_var(lowest, highest, f"meal_{key}_{position}")
            model.add(total == _weighted(meal_terms[key]))
            day_terms[key].append((total, 1))
            if key == "kcal":
                model.add(total >= math.floor(energy * meal_tol[0] * SCALE))
                model.add(total <= math.ceil(energy * meal_tol[1] * SCALE))

    for key in MACROS:
        target = targets[key] * SCALE
        low_share, high_share = day_tol[key]
        total = _weighted(day_terms[key])
        model.add(total >= math.floor(target * low_share))
        model.add(total <= math.ceil(target * high_share))
        gap = model.new_int_var(0, math.ceil(target * 2), f"deviation_{key}")
        model.add(gap >= total - round(target))
        model.add(gap >= round(target) - total)
        # Scaled so that 1 % off costs about the same for every macro.
        costs.append((gap, max(1, round(WEIGHTS["macros"] * 10 / target))))

    # Never the same dish twice in a day.
    by_recipe: dict[str, list] = {}
    for (_, recipe_id), pick in picks.items():
        by_recipe.setdefault(recipe_id, []).append(pick)
    for uses in by_recipe.values():
        if len(uses) > 1:
            model.add(sum(uses) <= 1)

    for foods, max_meals in weekly_caps(prefs, catalog):
        limited = [
            pick
            for (_, recipe_id), pick in picks.items()
            if foods & {item.ingredient for item in catalog.recipes[recipe_id].items}
        ]
        if limited:
            model.add(sum(limited) <= max_meals)

    if request.fiber_target:
        goal = round(request.fiber_target * SCALE)
        shortfall = model.new_int_var(0, goal, "fiber_shortfall")
        model.add(shortfall >= goal - _weighted(fiber_terms))
        costs.append((shortfall, WEIGHTS["fiber"]))

    if request.optimize:
        model.minimize(_weighted(costs))

    solver = cp_model.CpSolver()
    for name, value in FAST_PARAMETERS.items():
        setattr(solver.parameters, name, value)
    solver.parameters.random_seed = 17
    solver.parameters.num_workers = request.workers
    if request.deterministic:
        # Workers take turns on one thread and the limit counts work, not seconds:
        # the same request gives the same day on any machine.
        solver.parameters.interleave_search = request.workers > 1
        solver.parameters.max_deterministic_time = request.time_limit
    else:
        solver.parameters.max_time_in_seconds = request.time_limit

    status = STATUS.get(solver.solve(model), "unknown")
    size = {"recipes": len(picks), "variants": sum(len(o) for o in portions.values())}
    if status == "unknown" and request.optimize:
        # Nothing found in time: settle for any valid day, which is much faster.
        model.clear_objective()
        status = STATUS.get(solver.solve(model), "unknown")
        size["unoptimized"] = True

    result = DayResult(status, model_size=size)
    if result.ok:
        result.objective = solver.objective_value
        for (position, recipe_id), pick in picks.items():
            if not solver.value(pick):
                continue
            options = portions[(position, recipe_id)]
            variant = next(v for var, v in options if solver.value(var))
            added = []
            for var, complement in extras[position]:
                if solver.value(var):
                    added.append((complement.id, solver.value(var)))
            slot = prefs.slots[position]
            meal = MealChoice(request.day, position, slot, recipe_id, variant, added)
            result.meals.append(meal)
        result.meals.sort(key=lambda meal: meal.position)
    result.wall_time = time.monotonic() - started
    return result


def diagnose_day(request: DayRequest, catalog: Catalog) -> list[dict]:
    """Relaxes one rule at a time until the day becomes possible."""
    meals = request.prefs.meals_per_day
    findings = []
    for code, message in RELAXATIONS.items():
        if code in request.relax:
            continue
        if code == "countries" and not request.prefs.countries:
            continue
        if code == "more_meals":
            if meals >= 5:
                continue
            prefs = replace(request.prefs, meals_per_day=meals + 1)
            probe = replace(request, prefs=prefs, optimize=False)
        else:
            probe = replace(request, relax=request.relax | {code}, optimize=False)
        # Any valid day answers the question, no need to optimize.
        solves = solve_day(probe, catalog).ok
        findings.append({"code": code, "message": message, "solves": solves})
        if solves:
            break
    return findings
