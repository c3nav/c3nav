import math
from dataclasses import dataclass, field
from functools import cached_property
from typing import Never

import numpy as np
from numpy.typing import NDArray
from shapely import unary_union
from shapely.affinity import scale, translate
from shapely.geometry.multipoint import MultiPoint

from c3nav.mapdata.utils.cache import GeometryIndexed


class Mask2D(GeometryIndexed):
    dtype = np.bool


class Altitudes2D(GeometryIndexed):
    dtype = np.int32


@dataclass
class ZConvexVolumeBuilder:
    mask: Mask2D = field(default_factory=lambda: Mask2D(resolution=1))
    min_altitudes: Altitudes2D = field(default_factory=lambda: Altitudes2D(resolution=1))
    max_altitudes: Altitudes2D = field(default_factory=lambda: Altitudes2D(resolution=1))

    def get_geometry(self, geometry) -> ZConvexVolumeBuilderSelection:
        index_geometry = scale(geometry, 10, 10, origin=(0, 0))
        indexed_bounds = self.mask.get_geometry_bounds(index_geometry)
        self.mask.fit_bounds(*indexed_bounds)
        self.min_altitudes.fit_bounds(*indexed_bounds)
        self.max_altitudes.fit_bounds(*indexed_bounds)
        mask = self.mask.get_geometry_cells(index_geometry)
        return ZConvexVolumeBuilderSelection(builder=self, mask=mask)

    def make_volume(self) -> ZConvexVolume:
        full_min_altitude = np.min(self.min_altitudes.data[self.mask.data]) - 1
        full_max_altitude = np.max(self.max_altitudes.data[self.mask.data]) + 1

        full_range = full_max_altitude - full_min_altitude
        bounds = np.array((
            (self.min_altitudes.y, self.min_altitudes.x, full_min_altitude),
            (self.min_altitudes.y+self.mask.shape[0], self.min_altitudes.x+self.mask.shape[1], full_max_altitude),
        ), dtype=np.int32)

        dtype = np.min_scalar_type(full_range)
        #print("make_volume", dtype, "full_range:", full_min_altitude, full_max_altitude, full_range)

        unmask = np.logical_not(self.mask.data)
        min_altitudes = (self.min_altitudes.data - full_min_altitude).astype(dtype)
        max_altitudes = (self.max_altitudes.data - full_min_altitude).astype(dtype)
        min_altitudes[unmask] = 0
        max_altitudes[unmask] = 0

        return ZConvexVolume(
            bounds=bounds,
            min_altitudes=min_altitudes,
            max_altitudes=None if np.all(min_altitudes == max_altitudes) else max_altitudes,
        )


@dataclass
class ZConvexVolumeBuilderSelection:
    builder: ZConvexVolumeBuilder
    mask: NDArray

    @cached_property
    def _fullmask(self):
        fullmask = np.zeros((self.mask.shape[0] + 1, self.mask.shape[1] + 1), dtype=np.bool)
        fullmask[:-1, :-1][self.mask] = True
        fullmask[:-1, 1:][self.mask] = True
        fullmask[1:, :-1][self.mask] = True
        fullmask[1:, 1:][self.mask] = True
        return fullmask

    @property
    def coordinates(self):
        return (np.argwhere(self._fullmask).astype(np.float32) + np.array([self.builder.min_altitudes.y,
                                                                           self.builder.min_altitudes.x])) / 10

    def _get_full_values(self, values, func):
        full_values = np.zeros(self._fullmask.shape, dtype=np.int16)
        full_values[self._fullmask] = values
        return func(
            func(
                full_values[:-1, :-1],
                full_values[:-1, 1:]
            ),
            func(
                full_values[1:, :-1],
                full_values[1:, 1:]
            )
        )

    def set(self, values):
        values = np.asarray(values)
        self.builder.mask.data[self.mask] = True
        if not values.shape:
            self.builder.min_altitudes.data[self.mask] = int(math.floor(values * 10))
            self.builder.max_altitudes.data[self.mask] = int(math.ceil(values * 10))
        else:
            self.builder.min_altitudes.data[self.mask] = self._get_full_values(
                np.floor(values * 10).astype(np.int16),
                np.minimum
            )[self.mask]
            self.builder.max_altitudes.data[self.mask] = self._get_full_values(
                np.ceil(values * 10).astype(np.int16),
                np.maximum
            )[self.mask]


@dataclass
class ZConvexVolume:
    resolution: int | float = 0.1
    bounds: NDArray = field(default_factory=lambda: np.zeros((2, 3)))
    min_altitudes: NDArray = field(default_factory=lambda: np.empty((0, 0), dtype=np.uint8))
    max_altitudes: NDArray | None = None

    """
    @classmethod
    def from_router_space(cls, rs: "RouterSpace", min_height: int, max_height: int) -> BinaryVolume:
        max_altitude = np.max(max_altitudes)
        altitude_range = max_altitude

        min_altititudes = rs.np_altitudes.data[:, ::2]
        max_altititudes = rs.np_altitudes.data[:, 1::2]

        coo = rs.np_altitudes[:, ::2].tocoo()
        cols, rows = coo.cols, coo.rows
        del coo

        z = np.arange(min_height, max_altitude+max_height+1)
        out = np.zeros((np.altitudes.shape[0], np.altitudes.shape[1] // 2, z.shape[0]), dtype=np.bool)
        sparse_mask = np.logical_and(
            np.less_equal(min_altitudes.reshape((-1, 1)), z.reshape((1, -1))),
            np.greater_equal(max_altitudes.reshape((-1, 1)), z.reshape((1, -1))),
        )
        del z
        out[rows, cols] = sparse_mask
        del rows, cols

        return BinaryVolume(
            offset=np.array(rs.np_altitudes_offset),
            array=out,
        )
    """

    def __bool__(self):
        return bool(self.min_altitudes.size)

    def with_height(self, min_height: int, max_height: int):
        #print(self.offset)
        #print("max!!", np.max(self.min_altitudes))
        #print("max!!", np.max((self.min_altitudes if self.max_altitudes is None else self.max_altitudes)+(max_height-min_height)))
        #print(self.z_max)
        return ZConvexVolume(
            min_max_yxz=self.min_max_yxz + np.array([
                0, 0, min_height,
                0, 0, max_height,
            ], dtype=np.int32),
            min_altitudes=self.min_altitudes,
            max_altitudes=(
                (self.min_altitudes if self.max_altitudes is None else self.max_altitudes)
                + (self.min_altitudes != 0)*(max_height-min_height)
            ),
        )

    """
    def intersect(self, other: ZConvexVolume) -> Never:
        if not self or not other:
            return
        this_end = self.offset[:2] + self.min_altitudes.shape
        other_end = other.offset[:2] + other.min_altitudes.shape

        new_offset = np.maximum(self.offset, other.offset)
        new_end = np.minimum(this_end, other_end)

        this_new_off = new_offset - self.offset[:2]
        other_new_off = new_offset - other.offset[:2]

        # get slices
        this_slice = tuple(slice(a, b) for a, b in zip(this_new_off[:2], new_end-self.offset[:2]))
        other_slice = tuple(slice(a, b) for a, b in zip(other_new_off[:2], new_end-other.offset[:2]))

        has_max = self.max_altitudes is not None

        # todo: keep types small here later
        self.min_altitudes = self.min_altitudes[this_slice]
        if has_max:
            self.max_altitudes = self.max_altitudes[this_slice]

        other_min = other.min_altitudes[other_slice]
        other_max = other.max_altitudes[other_slice]

        self.offset[:2] = new_offset[:2]

        # get set values
        this_mask = self.min_altitudes != 0
        other_mask = other_min != 0
        both_mask = np.logical_and(this_mask, other_mask)

        self_min = self.min_altitudes[both_mask].astype(np.int16) + self.offset[2]
        del self.min_altitudes
        if has_max:
            self_max = self.max_altitudes[both_mask].astype(np.int16) + self.offset[2]
            del self.max_altitudes

        # calculate new min and max
        if has_max:
            new_min = np.maximum(self_min, other_min[both_mask].astype(np.int16)+other.offset[2])
            new_max = np.minimum(self_max, other_max[both_mask].astype(np.int16)+other.offset[2])
        else:
            new_min = np.logical_and(
                self_min >= other_min[both_mask].astype(np.int16)+other.offset[2],
                self_min <= other_max[both_mask].astype(np.int16) + other.offset[2],
            ).astype(np.uint8)
            new_max = None

        self._finalize_intersect(other_min.shape, both_mask, new_min, new_max)
    """

    def _finalize_intersect(self, shape, both_mask, new_min, new_max):
        # valid new values
        #print("new_min:", np.min(new_min), np.max(new_min))
        #print("new_max:", np.min(new_max), np.max(new_max))
        if new_max is not None:
            valid = new_min <= new_max
            invalid = np.logical_not(valid)
            new_min[invalid] = 0
            new_max[invalid] = 0

            if np.all(invalid):
                self._clear()
                return

            new_min_val = np.min(new_min[valid]) - 1
            new_max_val = np.max(new_max[valid])
            new_dtype = np.min_scalar_type(new_max_val-new_min_val)

            self.min_altitudes = np.zeros(shape=shape, dtype=new_dtype)
            self.max_altitudes = np.zeros(shape=shape, dtype=new_dtype)
            self.min_altitudes[both_mask] = new_min-new_min_val
            self.max_altitudes[both_mask] = new_max-new_min_val
            self.bounds[:, 2] = (new_min_val, new_max_val+1)
            self.z_max = new_max_val
        elif new_min.size:
            self.min_altitudes = np.zeros(shape=shape, dtype=np.uint8)
            self.min_altitudes[both_mask] = new_min-new_min
        else:
            self._clear()
            return

        self._crop()

    def _crop(self):
        if self.max_altitudes is not None and np.any((self.min_altitudes != 0) != (self.max_altitudes != 0)):
            raise ValueError("this should never happen")

        # this can probably be done with less memory
        y_used = np.argwhere(np.any(self.min_altitudes != 0, axis=1))
        x_used = np.argwhere(np.any(self.min_altitudes != 0, axis=0))
        # print("y_used", np.any(self.min_altitudes != 0, axis=1))
        # print("x_used", np.any(self.min_altitudes != 0, axis=0))

        miny, maxy = (np.min(y_used), np.max(y_used) + 1) if y_used.size else (None, None)
        minx, maxx = (np.min(x_used), np.max(x_used) + 1) if x_used.size else (None, None)

        if not (miny is None or minx is None):
            self.bounds[:, :2] = np.array([
                [miny, minx],
                [maxy, maxx],
            ]) + self.bounds[0, :2]
            self.min_altitudes = self.min_altitudes[miny:maxy, minx:maxx]
            if self.max_altitudes is not None:
                self.max_altitudes = self.max_altitudes[miny:maxy, minx:maxx]
        else:
            self._clear()

    def _clear(self):
        self.offset = np.array([0, 0, 0])
        self.min_altitudes = np.zeros((0, 0))
        self.max_altitudes = None

    @staticmethod
    def _get_sphere(bounds: NDArray, center: NDArray, radius: float | int):
        """
        :param bounds: ((miny, minx, minz), (maxy, maxx, maxz)) divided by resolution
        :param center: (y, x, z) divided by resolution
        :param radius: divided by resolution
        """
        radius_squared = np.ceil(radius ** 2)
        radius_squared_dtype = np.min_scalar_type(radius_squared)
        radius_squared = radius_squared.astype(radius_squared_dtype)

        if bounds[0, 2] <= center[2] < bounds[1, 2] or True:
            relevant_radius = radius
        else:
            # todo: bring this back
            off = (self.offset[2] - center[2]) if center[2] < self.offset[2] else (center[2] - self.z_max + 2)
            squared = radius_squared - off ** 2
            if squared < 0:
                self._clear()
                return None, None
            relevant_radius = np.sqrt(squared)

        other_bounds = np.floor(
            center.astype(float).reshape((1, 3))
            + np.array([-1, 1]).reshape((2, 1)) * np.array((relevant_radius, relevant_radius, radius)).reshape((1, 3))
            + np.array([0, 1]).reshape((2, 1))
        ).astype(np.int32)
        #print("AA radius", radius)
        #print("AA center", center)
        #print("AA other bounds", other_bounds)
        #print("AA -expected size", other_bounds[1] - other_bounds[0])

        new_bounds = np.array((
            np.maximum(bounds[0], other_bounds[0]),
            np.minimum(bounds[1], other_bounds[1]),
        ))
        #print("AA new bounds", new_bounds)
        #print("AA -expected size", new_bounds[1] - new_bounds[0])
        #print("AA new bounds", new_bounds)

        if np.any(new_bounds[0] >= new_bounds[1]+1):
            return None, None

        y = np.arange(*(new_bounds[:, 0]-center[0]))
        x = np.arange(*(new_bounds[:, 1]-center[1]))
        y[y > 0] -= 1
        x[x > 0] -= 1
        y **= 2
        x **= 2
        relative_z_squared = (radius_squared - y).reshape((-1, 1)) - x

        return new_bounds, relative_z_squared

    @classmethod
    def get_sphere(cls, resolution, bounds, center: NDArray, radius: int | float) -> ZConvexVolume:
        """
        :param resolution:
        :param bounds: ((minx, miny, minz), (maxx, maxy, maxz)) NOT divided by resolution
        :param center: (x, y, z) NOT divided by resolution
        :param radius: NOT divided by resolution
        """
        bounds = (bounds[:, (1, 0, 2),] // resolution + np.array([0, 1]).reshape((2, 1))).astype(np.int32)
        center = (center[(1, 0, 2),] // resolution).astype(np.int32)
        #print("bounds", bounds)
        new_bounds, relative_z_squared = cls._get_sphere(
            bounds=bounds+np.array([[0, 0, 1], [0, 0, 0]]),
            center=center,
            radius=radius / resolution,
        )
        #print("new_bounds", new_bounds)
        #print("relative_z_suqared", relative_z_squared.shape)

        if relative_z_squared is None:
            return EmptyZConvexVolume

        relative_z = np.sqrt(relative_z_squared).astype(np.int16)
        nan_mask = relative_z_squared < 0
        del relative_z_squared

        new_min = np.clip(center[2] - relative_z, a_min=new_bounds[0, 2], a_max=new_bounds[1, 2])
        new_max = np.clip(center[2] + relative_z, a_min=new_bounds[0, 2], a_max=new_bounds[1, 2])
        del relative_z

        if not np.any(new_min):
            return EmptyZConvexVolume

        new_min -= new_bounds[0, 2] - 1
        new_max -= new_bounds[0, 2] - 1
        new_min[nan_mask] = 0
        new_max[nan_mask] = 0

        volume = ZConvexVolume(
            resolution=resolution,
            bounds=new_bounds,
            min_altitudes=new_min,
            max_altitudes=new_max,
        )
        volume._crop()
        return volume

    def intersect_sphere(self, center: NDArray, radius: int | float):
        """
        :param center: (x, y, z) NOT divided by resolution
        :param radius: NOT divided by resolution
        """
        if not self:
            return

        new_bounds, relative_z_squared = self._get_sphere(
            bounds=self.bounds,
            center=(center[(1, 0, 2),] // self.resolution).astype(np.int32),
            radius=radius / self.resolution,
        )

        if new_bounds is None:
            return EmptyZConvexVolume

        """this_end = self.offset[:2] + self.min_altitudes.shape

        radius_squared = np.ceil(radius ** 2)
        radius_squared_dtype = np.min_scalar_type(radius_squared)
        radius_squared = radius_squared.astype(radius_squared_dtype)

        #print("sphere:", tuple(int(i) for i in (*center[:2][::-1], center[2])), "r=", int(radius[0]))
        #print("volume offset", self.offset)
        #print("volume dimensions", self.min_altitudes.shape, "zmax:", self.z_max)

        if self.offset[2] <= center[2] <= self.z_max or True:

            relevant_radius = radius
        else:
            # todo: bring this back
            off = (self.offset[2] - center[2]) if center[2] < self.offset[2] else (center[2] - self.z_max + 2)
            squared = radius_squared - off ** 2
            if squared < 0:
                self._clear()
                return
            relevant_radius = np.sqrt(squared)


        other_offset = np.floor(center[:2][::-1].astype(float) - relevant_radius).astype(np.int32)
        other_end = np.ceil(center[:2][::-1].astype(float) + relevant_radius).astype(np.int32)

        new_offset = np.maximum(self.offset[:2], other_offset)
        new_end = np.minimum(this_end, other_end)

        y = np.arange(new_offset[0] - center[1], new_end[0] - center[1])
        x = np.arange(new_offset[1] - center[0], new_end[1] - center[0])

        if np.any(new_offset >= new_end):
            self._clear()
            return"""

        has_max = self.max_altitudes is not None

        # get slice
        #print("new_bounds", new_bounds)
        #print("self.bounds", self.bounds)
        #print("sub", (new_bounds-self.bounds[0]))
        #print("transp", (new_bounds-self.bounds[0]).transpose())
        #print("slice", (new_bounds-self.bounds[0]).transpose()[:2])
        #print("expected size from new_bounds", new_bounds[1]-new_bounds[0])
        #print("actual size of relative squared z", relative_z_squared.shape)
        #print("expected size from self.bounds", self.bounds[1] - self.bounds[0])
        #print("actual size of data", self.min_altitudes.shape)
        #print(new_bounds, self.bounds)
        this_slice = tuple(
            slice(a, b) for a, b in (new_bounds-self.bounds[0]).transpose()[:2]
        )
        self.min_altitudes = self.min_altitudes[this_slice]
        if has_max:
            self.max_altitudes = self.max_altitudes[this_slice]

        self.bounds[:, :2] = new_bounds[:, :2]
        shape = self.min_altitudes.shape

        # get set values
        this_mask = self.min_altitudes != 0
        other_mask = relative_z_squared >= 0
        both_mask = np.logical_and(this_mask, other_mask)

        if not np.any(both_mask):
            self._clear()
            return

        relative_z = np.sqrt(relative_z_squared[both_mask]).astype(np.int16)
        del relative_z_squared

        self_min = self.min_altitudes[both_mask].astype(np.int16) + self.bounds[0, 2]
        if has_max:
            self_max = self.max_altitudes[both_mask].astype(np.int16) + self.bounds[0, 2]
            del self.max_altitudes

            # calculate new min and max
            new_min = np.clip(center[2]-relative_z, a_min=self_min, a_max=self_max)
            new_max = np.clip(center[2]+relative_z, a_min=self_min, a_max=self_max)
        else:
            print("has no max")
            new_min = np.logical_and(
                self_min >= center[2]-relative_z,
                self_min <= center[2]+relative_z,
            ).astype(np.uint8) * self.bounds[0, 2]
            new_max = None

        self._finalize_intersect(shape, both_mask, new_min, new_max)

    def get_volume(self) -> float:
        """ in m³ """
        if not self.min_altitudes.size:
            return 0
        if self.max_altitudes is None:
            return np.sum(self.min_altitudes != 0) * (self.resolution ** 3)
        return np.sum(self.max_altitudes - self.min_altitudes + 1) * (self.resolution ** 3)

    def get_average(self) -> NDArray:
        mask = (self.min_altitudes != 0)
        nums = self.max_altitudes-self.min_altitudes
        nums[mask] += 1
        y = np.sum(np.arange(self.bounds[0, 0], self.bounds[1, 0], dtype=float) * np.sum(nums, axis=1)) * self.resolution
        x = np.sum(np.arange(self.bounds[0, 1], self.bounds[1, 1], dtype=float) * np.sum(nums, axis=0)) * self.resolution
        #print("avg→bounds", self.bounds)
        #print("avg→mins", self.min_altitudes+self.bounds[0, 2])
        #print("avg→maxs", self.max_altitudes+self.bounds[0, 2])
        #print("avg→nums", nums)
        #print("avg→sums", (self.min_altitudes.astype(float) + self.max_altitudes.astype(float) + self.bounds[0, 2]*2) * nums / 2)
        z = np.sum(
            (self.min_altitudes.astype(float) + self.max_altitudes.astype(float) + self.bounds[0, 2]*2) * nums / 2
        ) * self.resolution
        total = np.sum(nums, dtype=float)
        #print("zavg", z/total)
        return np.array((x, y, z, total))



    def get_max_xy_distance(self, xy) -> NDArray:
        y = np.arange(self.bounds[0, 0], self.bounds[1, 0], dtype=float)-(xy[1]*self.resolution)
        x = np.arange(self.bounds[0, 1], self.bounds[1, 1], dtype=float)-(xy[0]*self.resolution)

        y[y > 0] -= 1
        x[x > 0] -= 1
        y **= 2
        x **= 2

        relative_z_squared = (y).reshape((-1, 1)) + x
        return np.sqrt(np.max(relative_z_squared[self.min_altitudes != 0]))

    def get_2d_poly(self):
        xy = (np.argwhere(self.min_altitudes != 0) * self.resolution + self.bounds[0, :2])[:, ::-1]
        points = MultiPoint(xy)
        return unary_union((
            points,
            translate(points, xoff=self.resolution),
            translate(points, yoff=self.resolution),
            translate(points, xoff=self.resolution, yoff=self.resolution)
        )).convex_hull


EmptyZConvexVolume = ZConvexVolume()
