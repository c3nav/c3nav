import math
from functools import cached_property

import numpy as np
from pydantic.main import BaseModel
from pydantic.type_adapter import TypeAdapter
from shapely import Point
from shapely.affinity import scale, translate, rotate


def deg2pos(lat_deg, lon_deg):
    lat_rad = math.radians(lat_deg)
    xpos = (lon_deg + 180.0) / 360.0
    ypos = math.asinh(math.tan(lat_rad)) / math.pi / 2.0
    return ypos, xpos


class NocTransformLayerSchema(BaseModel):
    level_id: int
    scale: float | int
    rotate: float | int
    offset: tuple[float, float]
    origin: tuple[float, float] = (0, 0)

    def convert(self, lat, lng) -> Point:
        return rotate(scale(
            translate(Point(*reversed(deg2pos(lat, lng))), *self.offset),
            xfact=self.scale, yfact=self.scale, origin=self.origin
        ), self.rotate, self.origin)


class NocTwoPointLayerSchema(BaseModel):
    level_id: int
    latlng1_noc: tuple[float, float]
    latlng1_nav: tuple[float, float]
    latlng2_noc: tuple[float, float]
    latlng2_nav: tuple[float, float]
    rotate: float | int | None = None

    @cached_property
    def to_transform(self) -> NocTransformLayerSchema:
        diff_noc = np.array(deg2pos(*self.latlng1_noc)) - np.array(deg2pos(*self.latlng2_noc))
        diff_nav = np.array(self.latlng1_nav) - np.array(self.latlng2_nav)
        scale = np.linalg.norm(diff_nav) / np.linalg.norm(diff_noc)
        rotate = (
            np.degrees(np.arctan2(*diff_nav)) - np.degrees(np.arctan2(*diff_noc))
            if self.rotate is None else self.rotate
        )
        offset = np.array(self.latlng1_nav) - np.array(deg2pos(*self.latlng1_noc))
        return NocTransformLayerSchema(
            level_id=self.level_id,
            scale=scale,
            rotate=rotate,
            offset=tuple(offset[::-1]),
            origin=tuple(self.latlng1_nav[::-1]),
        )

    def convert(self, lat, lng) -> Point:
        return self.to_transform.convert(lat, lng)


NocLayersSchema = TypeAdapter(dict[str, NocTransformLayerSchema | NocTwoPointLayerSchema])
