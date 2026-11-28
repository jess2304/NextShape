"""Tests of the one-day solver.

check_day recomputes every rule from the result instead of trusting the solver.
"""

import pytest
from coach.domain.catalog import get_catalog
from coach.domain.complements import allowed_complements
from coach.domain.engine import build_candidates, plan_day
from coach.domain.portions import matches_variant
from coach.domain.preferences import FoodPreferences, compile_rules, with_body_cautions
from coach.domain.solver import (
    DAILY_TOLERANCE,
    MACROS,
    MAX_COMPLEMENTS,
    MEAL_TOLERANCE,
    DayRequest,
    solve_day,
    time_budget,
    weekly_caps,
)
from coach.domain.targets import BodyProfile, compute_targets

# Deterministic on one worker: same result on any machine.
FAST = {"deterministic": True, "workers": 1, "time_limit": 1.0}
# The model rounds values to tenths.
SLACK = 1.0

WOMAN = ("F", 32, 168, 62, "modere", "perte")
MAN = ("H", 30, 178, 80, "modere", "maintien")
BIG = ("H", 25, 190, 105, "intense", "prise")
PREGNANT = ("F", 33, 168, 70, "leger", "maintien")


@pytest.fixture(scope="module")
def catalog():
    return get_catalog()


def plan(catalog, data, body, cautions=None, **options):
    prefs = with_body_cautions(FoodPreferences.from_dict(data, catalog), cautions)
    targets = compute_targets(BodyProfile(*body, **(cautions or {})))
    result = plan_day(targets, prefs, catalog, **{**FAST, **options})
    return result, prefs, targets


def check_day(result, prefs, targets, catalog, day=0):
    assert result.ok, result.diagnosis
    assert [meal.slot for meal in result.meals] == list(prefs.slots)
    rules = compile_rules(prefs, catalog)
    allowed = {c.id: c for c in allowed_complements(rules, catalog)}
    recipes = [catalog.recipes[meal.recipe_id] for meal in result.meals]
    assert len({r.id for r in recipes}) == len(recipes)

    day_total = dict.fromkeys(MACROS, 0.0)
    for meal, recipe, share in zip(result.meals, recipes, prefs.shares):
        assert meal.day == day and meal.slot in recipe.slots
        assert rules.recipe_reason(recipe, catalog) is None, recipe.id
        assert recipe.time_active <= time_budget(prefs, day), recipe.id
        assert matches_variant(recipe, list(meal.variant.grams), catalog), recipe.id
        extras = sum(units for _, units in meal.complements)
        assert extras <= MAX_COMPLEMENTS[meal.slot]

        meal_total = {key: getattr(meal.variant, key) for key in MACROS}
        for complement_id, units in meal.complements:
            assert complement_id in allowed, complement_id
            complement = allowed[complement_id]
            assert meal.slot in complement.slots and 1 <= units <= complement.max_units
            for key in MACROS:
                meal_total[key] += complement.nutrients[key] * units

        energy = targets.kcal * share
        low, high = MEAL_TOLERANCE
        assert energy * low - SLACK <= meal_total["kcal"], meal.slot
        assert meal_total["kcal"] <= energy * high + SLACK, meal.slot
        for key in MACROS:
            day_total[key] += meal_total[key]

    for key in MACROS:
        low, high = DAILY_TOLERANCE[key]
        target = targets.macros[key]
        assert target * low - SLACK <= day_total[key] <= target * high + SLACK, key
    return recipes


def signature(result):
    return [(m.recipe_id, m.variant.grams, m.complements) for m in result.meals]


def test_a_standard_day_respects_every_rule(catalog):
    result, prefs, targets = plan(catalog, {}, WOMAN)
    check_day(result, prefs, targets, catalog)


def test_vegan_day_with_four_meals(catalog):
    data = {"diet": "vegan", "meals_per_day": 4}
    result, prefs, targets = plan(catalog, data, MAN)
    recipes = check_day(result, prefs, targets, catalog)
    assert [m.slot for m in result.meals] == ["breakfast", "lunch", "dinner", "snack"]
    assert all("vegan" in recipe.diets for recipe in recipes)


def test_pregnancy_day_is_safe(catalog):
    data = {"diet": "pescetarian"}
    result, prefs, targets = plan(catalog, data, PREGNANT, {"pregnant": True})
    recipes = check_day(result, prefs, targets, catalog)
    [(fish, max_meals)] = weekly_caps(prefs, catalog)
    with_fish = [r for r in recipes if fish & {i.ingredient for i in r.items}]
    assert len(with_fish) <= max_meals


def test_the_fish_cap_binds(catalog):
    # Only tuna or sea bream for lunch and dinner. Pregnancy allows one such meal,
    # so the day is impossible; without the pregnancy, it is not.
    targets = compute_targets(BodyProfile(*PREGNANT))
    fish = set(catalog.ontology["cautions"]["pregnancy"]["weekly_max"]["ingredients"])
    outcomes = {}
    for pregnant in (False, True):
        prefs = FoodPreferences.from_dict({"diet": "pescetarian"}, catalog)
        prefs = with_body_cautions(prefs, {"pregnant": pregnant})
        rules = compile_rules(prefs, catalog)
        pool = []
        for candidate in build_candidates(rules, prefs, catalog):
            recipe = candidate.recipe
            is_main = {"lunch", "dinner"} & set(recipe.slots)
            if not is_main or fish & {i.ingredient for i in recipe.items}:
                pool.append(candidate)
        complements = allowed_complements(rules, catalog)
        request = DayRequest(targets.macros, prefs, pool, complements, **FAST)
        outcomes[pregnant] = solve_day(request, catalog)
    assert outcomes[False].ok
    assert outcomes[True].status == "infeasible"


def test_weekday_time_budget(catalog):
    data = {"minutes_weekday": 15, "minutes_weekend": 60}
    result, prefs, targets = plan(catalog, data, WOMAN, day=2)
    check_day(result, prefs, targets, catalog, day=2)
    assert time_budget(prefs, 4) == 15 and time_budget(prefs, 5) == 60


def test_chosen_cuisines_rule_lunch_and_dinner(catalog):
    result, prefs, targets = plan(catalog, {"countries": ["TN"]}, MAN)
    check_day(result, prefs, targets, catalog)
    mains = [m for m in result.meals if m.slot in ("lunch", "dinner")]
    assert {catalog.recipes[m.recipe_id].country for m in mains} == {"TN"}


def test_same_request_same_day(catalog):
    first, _, _ = plan(catalog, {}, MAN, seed=4)
    second, _, _ = plan(catalog, {}, MAN, seed=4)
    assert signature(first) == signature(second)


def test_impossible_day_says_what_to_relax(catalog):
    # 4,000 kcal in two meals: no dish has a 2,000 kcal portion.
    result, _, _ = plan(catalog, {"meals_per_day": 2}, BIG)
    assert result.status == "infeasible" and not result.meals
    assert result.diagnosis[0]["code"] == "no_portion"
    *tried, last = result.diagnosis[1:]
    assert not any(finding["solves"] for finding in tried)
    assert last["code"] == "more_meals" and last["solves"]

    result, prefs, targets = plan(catalog, {"meals_per_day": 3}, BIG)
    check_day(result, prefs, targets, catalog)


def test_an_empty_meal_is_named_and_no_relaxation_is_invented(catalog):
    data = {"diet": "vegan", "allergens": ["gluten", "soy", "peanuts", "nuts"]}
    result, _, _ = plan(catalog, data, MAN)
    assert result.status == "infeasible"
    first = result.diagnosis[0]
    assert first["code"] == "empty_slot" and "Petit-déjeuner" in first["message"]
    assert not any(finding["solves"] for finding in result.diagnosis)
