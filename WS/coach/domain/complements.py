"""Simple foods (fruit, yogurt, bread...) the solver can add to a meal."""

from __future__ import annotations

from . import nutrients as N
from .catalog import Catalog
from .preferences import ExclusionRules
from .solver import Complement

KEYS = ("kcal", "protein", "fat", "carbs", "fiber")


def allowed_complements(rules: ExclusionRules, catalog: Catalog) -> list[Complement]:
    result = []
    for ident, spec in catalog.complements.items():
        ingredient = catalog.ingredients[spec["ingredient"]]
        if rules.ingredient_reason(ingredient):
            continue
        values = N.scale(ingredient.per100, spec["grams"])
        result.append(
            Complement(
                id=ident,
                label=spec["label"],
                ingredient=ingredient.id,
                grams=float(spec["grams"]),
                slots=tuple(spec["slots"]),
                max_units=int(spec.get("max", 1)),
                nutrients={key: values[key] or 0.0 for key in KEYS},
            )
        )
    return result
