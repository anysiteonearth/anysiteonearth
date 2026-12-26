"""What the analyst adds to a site: focus, corrected heights, massing schemes, notes, checks."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Metres = Annotated[float, Field(ge=-1000, le=1000)]
Height = Annotated[float, Field(ge=1, le=900)]
Key = Annotated[str, Field(min_length=1, max_length=120)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PlanPoint(Strict):
    x: Metres  # metres east of the scene centre
    z: Metres  # metres south of the scene centre


class HeightOverride(Strict):
    height_m: Height
    basis: Literal["counted_floors", "measured", "document", "guess"]
    note: str = Field(default="", max_length=300)


class Mass(PlanPoint):
    id: Key
    width_m: float = Field(ge=2, le=500)
    depth_m: float = Field(ge=2, le=500)
    height_m: Height
    rotation_deg: float = Field(default=0, ge=-360, le=360)  # clockwise seen from above


class Scheme(Strict):
    id: Key
    name: str = Field(min_length=1, max_length=80)
    masses: list[Mass] = Field(default_factory=list, max_length=40)


class SiteNote(PlanPoint):
    id: Key
    text: str = Field(min_length=1, max_length=500)


class CheckResult(Strict):
    done: bool = False
    finding: str = Field(default="", max_length=500)


class SitePlan(Strict):
    name: str = Field(default="", max_length=120)
    focus: PlanPoint = PlanPoint(x=0, z=0)
    heights: dict[Key, HeightOverride] = Field(default_factory=dict, max_length=1500)
    schemes: list[Scheme] = Field(default_factory=list, max_length=8)
    notes: list[SiteNote] = Field(default_factory=list, max_length=200)
    checks: dict[Key, CheckResult] = Field(default_factory=dict, max_length=200)
