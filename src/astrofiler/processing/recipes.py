# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Named finishing recipes (PROC-140): which steps to apply to a stack. Kept in the settings store."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields

from astrofiler import settings_store

from astrofiler.processing.settings import NAMESPACE

#: Which filters make up red, green and blue, by the start of the FILTER name.
COMBINATIONS = {"rgb": ("R", "G", "B"), "sho": ("S", "H", "O"), "hoo": ("H", "O", "O")}


@dataclass
class Recipe:
    name: str
    combine: str = ""                 # "", "rgb", "sho" or "hoo": make one colour image from mono stacks
    background: bool = True           # remove the sky gradient
    colour: bool = False              # plate solve, then calibrate colour against a star catalogue
    denoise: bool = False
    preview: bool = True              # also write a stretched JPEG

    def steps(self) -> list[str]:
        named = [(self.combine, f"combine {self.combine.upper()}"), (self.background, "background removal"),
                 (self.colour, "colour calibration"), (self.denoise, "denoise"), (self.preview, "preview")]
        return [name for on, name in named if on]


DEFAULT_RECIPES = (
    Recipe("Colour camera", colour=True),
    Recipe("Mono or narrowband"),
    Recipe("Hubble palette (SHO)", combine="sho"),
)


def load_recipes() -> list[Recipe]:
    stored = settings_store.get_setting(NAMESPACE, "recipes")
    if stored is None:
        return [Recipe(**asdict(recipe)) for recipe in DEFAULT_RECIPES]
    known = {f.name for f in fields(Recipe)}
    return [Recipe(**{k: v for k, v in item.items() if k in known}) for item in stored if item.get("name")]


def save_recipes(recipes: list[Recipe]) -> None:
    settings_store.set_setting(NAMESPACE, "recipes", [asdict(recipe) for recipe in recipes])


def find_recipe(name: str) -> Recipe | None:
    return next((recipe for recipe in load_recipes() if recipe.name == name), None)
