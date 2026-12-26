from __future__ import annotations

import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import chain
from operator import attrgetter
from typing import Union, Optional

import numpy as np
from django.utils.translation import gettext_lazy as _
from shapely import prepared
from shapely.geometry import JOIN_STYLE, LineString, MultiLineString, MultiPolygon, Polygon, GeometryCollection
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from c3nav.mapdata.models import Level, AltitudeMarker
from c3nav.mapdata.models.geometry.level import AltitudeAreaPoint, AltitudeArea
from c3nav.mapdata.utils.geometry import snap_to_grid_and_fully_normalized
from c3nav.mapdata.utils.geometry import cut_polygons_with_lines
from c3nav.mapdata.utils.index import Index
from c3nav.mapdata.utils.geometry import assert_multilinestring, assert_multipolygon, calculate_precision
from c3nav.mapdata.utils.geometry import unwrap_geom

logger = logging.getLogger('c3nav')


type AltitudeAreaLookup = dict[Union[float, frozenset[AltitudeAreaPoint]], dict[Union[Polygon, MultiPolygon], int]]


@dataclass
class CreationResult:
    modified: int = 0
    created: int = 0
    deleted: int = 0

    def __add__(self, other: CreationResult):
        return CreationResult(
            modified=self.modified + other.modified,
            created=self.created + other.created,
            deleted=self.deleted + other.deleted,
        )


@dataclass
class AltitudeAreaBuilderLevel:
    level: Level

    areas: set[int]
    ramps: Union[Polygon, MultiPolygon, GeometryCollection]
    obstacles_areas: list[Union[Polygon, MultiPolygon]]
    altitudemarkers: list[AltitudeMarker]

    build_areas: BuildAltitudeAreaDict[float | frozenset[AltitudeAreaPoint]] = None
    build_ramps: list[Union[Polygon, MultiPolygon]] = None


@dataclass
class BuildAltitudeArea:
    geometry: Union[Polygon, MultiPolygon, GeometryCollection]
    _add_geometry: list[Union[Polygon, MultiPolygon, GeometryCollection]] = field(default_factory=list, init=False)
    _prep: Optional[prepared.PreparedGeometry] = field(default=None, init=False, repr=False)

    def merge(self):
        if self._add_geometry:
            self.geometry = unary_union((self.geometry, *self._add_geometry))  # noqa
            self._add_geometry = []
            self._prep = None

    def add(self, geometry: Union[Polygon, MultiPolygon]):
        self._add_geometry.append(geometry)

    @property
    def desc(self):
        return f"{self.geometry.representative_point()} {self.geometry.area} m²"

    @property
    def prep(self):
        if self._prep is None:
            self._prep = prepared.prep(self.geometry)
        return self._prep


class BuildAltitudeAreaDict[T]:
    def __init__(self):
        self._dict: dict[T, BuildAltitudeArea] = {}
        self._idx_lookup: list[T] = []
        self._index: Index | None = None
        self._keep_index = False

    def __getitem__(self, key: T) -> BuildAltitudeArea:
        return self._dict[key]

    def __setitem__(self, key: T, area: BuildAltitudeArea):
        self._dict[key] = area
        if not self._keep_index:
            self._index = None
            self._idx_lookup = []

    def add(self, key: T, geometry: BaseGeometry):
        if key in self._dict:
            self._dict[key].add(geometry)
        else:
            self._dict[key] = BuildAltitudeArea(geometry)

    def __contains__(self, key: T) -> bool:
        return key in self._dict

    def __len__(self):
        return len(self._dict)

    @property
    def index(self):
        if self._index is None:
            self._index = Index()
            self._idx_lookup = []
            for i, (key, area) in enumerate(self._dict.items()):
                self._index.insert(i, area.geometry)
                self._idx_lookup.append(key)
        return self._index

    def keep_index(self):
        self._keep_index = True

    def lose_index(self):
        self._keep_index = False
        self._index = None
        self._idx_lookup = []

    def items(self):
        return self._dict.items()

    def values(self):
        return self._dict.values()

    def merge_all(self):
        for area in self._dict.values():
            area.merge()
        self._index = None

    def intersections(self, geometry: BaseGeometry) -> set[T]:
        return {key for key in (self._idx_lookup[i] for i in self.index.intersection(geometry))  # pragma: nobranch
                if self._dict[key].prep.intersects(geometry)}

    def _touches_in_line(self, area: BuildAltitudeArea, geometry: BaseGeometry) -> bool:
        return area.prep.touches(geometry) and assert_multilinestring(area.geometry.intersection(geometry))  # noqa

    def touches_in_line(self, geometry: BaseGeometry) -> set[T]:
        return {key for key in (self._idx_lookup[i] for i in self.index.intersection(geometry))  # pragma: nobranch
                if self._touches_in_line(self._dict[key], geometry)}

    def closest_straight(self, geometry: BaseGeometry) -> T:
        geometry_new = geometry.buffer(-10**-7)
        if geometry.is_empty:
            geometry_new = geometry.centroid
        return min(self.items(), key=lambda a: a[1].geometry.distance(geometry_new))[0]


class AltitudeAreaBuilder:
    def __init__(self):
        self.areas: list[BuildAltitudeArea] = []
        self.area_connections: list[tuple[int, int]] = []
        self.area_altitudes: dict[int, float] = {}
        self.levels: dict[int, AltitudeAreaBuilderLevel] = {}

        self.space_areas: dict[int, set[int]] = defaultdict(set)  # all non-ramp altitude areas present in the given space

    @classmethod
    def build(cls):
        cls()._build()

    """
    Collect
    """

    def _collect_space(self, level: Level, precision: float):
        # collect all accessible areas on this level
        buildings_geom = unary_union(tuple(unwrap_geom(building.geometry) for building in level.buildings.all()))
        spaces: dict[int, Union[Polygon, MultiPolygon]] = {}  # spaces by space id

        areas: list[Union[Polygon, MultiPolygon]] = []
        obstacles: list[Union[Polygon, MultiPolygon]] = []
        ramps: list[Union[Polygon, MultiPolygon]] = []
        stairs: list[Union[LineString, MultiLineString]] = []

        altitudemarkers = []
        for space in level.spaces.all():
            this_area = space.geometry
            if space.outside:
                this_area = this_area.difference(buildings_geom)
            this_area = this_area.difference(unary_union(
                tuple(unwrap_geom(c.geometry) for c in space.columns.all() if c.access_restriction_id is None) +
                tuple(unwrap_geom(h.geometry) for h in space.holes.all())),
            )

            if not this_area.area:
                print("space has no area:", space.pk)
                continue
            space_clip = this_area.buffer(precision, join_style=JOIN_STYLE.round, quad_segs=2)
            spaces[space.pk] = space_clip
            areas.append(this_area)

            obstacles.extend(
                space_clip.intersection(geom)
                for geom in chain(
                    (o.buffered_geometry for o in space.lineobstacles.all() if o.altitude == 0),
                    (unwrap_geom(o.geometry) for o in space.obstacles.all() if o.altitude == 0),
                )
            )
            ramps.append(space_clip.intersection(
                unary_union(tuple(unwrap_geom(r.geometry) for r in space.ramps.all()))
            ))
            stairs.append(space_clip.intersection(
                unary_union(tuple(unwrap_geom(stair.geometry) for stair in space.stairs.all()))
            ))

            for altitudemarker in space.altitudemarkers.all():
                if not this_area.intersects(unwrap_geom(altitudemarker.geometry)):
                    logger.error(
                        _('AltitudeMarker #%(marker_id)d in Space #%(space_id)d on Level %(level_label)s '
                          'is not placed in the space') % {'marker_id': altitudemarker.pk,
                                                           'space_id': space.pk,
                                                           'level_label': level.short_label})
                    continue
                altitudemarkers.append(altitudemarker)

        altitudemarkers.sort(key=attrgetter("altitude"), reverse=True)

        return areas, ramps, stairs, obstacles, spaces, altitudemarkers

    def _join_trivial_obstacle_areas(
            self, accessible_areas: BuildAltitudeAreaDict,
            obstacle_areas: list[Union[Polygon, MultiPolygon]]
    ) -> list[Union[Polygon, MultiPolygon]]:
        logger.info(f'    - Joining trivial obstacle areas...')
        while True:
            # todo: make index part of a special list type
            old_obstacle_areas = obstacle_areas
            obstacle_areas = []
            added = False
            for area in old_obstacle_areas:
                matches = accessible_areas.touches_in_line(area)
                if len(matches) == 1:
                    accessible_areas[next(iter(matches))].add(area)
                    added = True
                    continue
                obstacle_areas.append(area)

            if not added:
                break
            accessible_areas.merge_all()
        return obstacle_areas

    def _assign_spaces(self, spaces: dict[int, Union[Polygon, MultiPolygon]],
                       accessible_areas: BuildAltitudeAreaDict, from_i: int):
        # assign areas to spaces
        space_index = Index()
        for pk, space_clip in spaces.items():
            space_index.insert(pk, space_clip)
        for area_i, area in accessible_areas.items():
            i = 0
            for space_id in space_index.intersection(area.geometry):
                if area.prep.intersects(spaces[space_id]):
                    self.space_areas[space_id].add(from_i+area_i)
                    i += 1
            if not i:  # pragma: nocover
                raise ValueError(f'- Area {area_i} {area.desc} has no space')

    def _prepare_level_graph(self, accessible_areas: BuildAltitudeAreaDict, from_i: int):
        logger.info(f'    - Preparing interpolation graph...')

        # determine connections between areas
        for i, area in accessible_areas.items():
            for j in accessible_areas.touches_in_line(area.geometry) - {i}:
                self.area_connections.append((i+from_i, j+from_i))

    def _assign_altitudemarkers(self, accessible_areas: BuildAltitudeAreaDict, altitudemarkers: list[AltitudeMarker],
                                from_i: int, level: str):
        # assign altitude markers to altitude areas
        logger.info(f'    - Assigning altitude markers...')

        for altitudemarker in altitudemarkers:
            matches = accessible_areas.intersections(unwrap_geom(altitudemarker.geometry))
            # logger.info(
            #     _(f'    - AltitudeMarker {altitudemarker.pk} {unwrap_geom(altitudemarker.geometry)} '
            #       f'in Space #{altitudemarker.space_id} on Level {level} matches: {matches}')
            # )
            if len(matches) == 1:
                this_i = next(iter(matches))+from_i
                if this_i not in self.area_altitudes:
                    self.area_altitudes[this_i] = float(altitudemarker.groundaltitude.altitude)

                    """
                    import matplotlib.pyplot as plt
                    ax = plt.axes([0.05, 0.05, 0.85, 0.85])  # [left, bottom, width, height]
                    from shapely.plotting import plot_polygon, plot_line
                    plot_polygon(accessible_areas._dict[next(iter(matches))].geometry, ax, add_points=False, facecolor="#00000020", edgecolor="#00000000")
                    # for cut in cuts:
                    #     plot_line(cut, ax, add_points=False, color="#ff0000", linewidth=1)
                    # for area in accessible_areas:
                    #     plot_polygon(area, ax, add_points=False, facecolor="#0000ff50", edgecolor="#0000ff")
                    # for area in obstacle_areas:
                    #     plot_polygon(area, ax, add_points=False, facecolor="#009950", edgecolor="#009900")
                    plt.show()
                    """

                    """logger.warning(
                        _(f'Assign {altitudemarker.pk} {unwrap_geom(altitudemarker.geometry)} '
                          f'in Space #{altitudemarker.space_id} on Level {level} '
                          f'with altitude of: {self.area_altitudes[this_i]}.')
                    )"""
                else:
                    """
                    import matplotlib.pyplot as plt
                    ax = plt.axes([0.05, 0.05, 0.85, 0.85])  # [left, bottom, width, height]
                    from shapely.plotting import plot_polygon, plot_line
                    plot_polygon(accessible_areas._dict[next(iter(matches))].geometry, ax, add_points=False,
                                 facecolor="#00000020", edgecolor="#00000000")
                    # for cut in cuts:
                    #     plot_line(cut, ax, add_points=False, color="#ff0000", linewidth=1)
                    # for area in accessible_areas:
                    #     plot_polygon(area, ax, add_points=False, facecolor="#0000ff50", edgecolor="#0000ff")
                    # for area in obstacle_areas:
                    #     plot_polygon(area, ax, add_points=False, facecolor="#009950", edgecolor="#009900")
                    plt.show()
                    """
                    logger.warning(
                        _(f'AltitudeMarker {altitudemarker.pk} {unwrap_geom(altitudemarker.geometry)} '
                          f'in Space #{altitudemarker.space_id} on Level {level} '
                          f'is on the same area as a different altitude marker '
                          f'(which has an altitude of: {self.area_altitudes[this_i]}.')
                    )
            elif len(matches) > 1:
                logger.warning(
                    _(f'AltitudeMarker {altitudemarker.pk} {unwrap_geom(altitudemarker.geometry)} '
                      f'in Space #{altitudemarker.space_id} on Level {level} '
                      f'is placed between accessible areas {matches} '
                      f'{tuple(accessible_areas[i].geometry.representative_point() for i in matches)}')
                )
            else:
                logger.warning(
                    _(f'AltitudeMarker {altitudemarker.pk} {unwrap_geom(altitudemarker.geometry)} '
                      f'in Space #{altitudemarker.space_id} on Level {level} '
                      f'is on an obstacle in between altitude areas')
                )

    def _collect_level(self, level: Level):
        logger.info(f'  - Level {level.short_label}')

        # how precise can be depends on how big our accessible geom is
        precision = calculate_precision(GeometryCollection([unwrap_geom(s.geometry) for s in level.spaces.all()]))
        logger.info(f'    - Precision: {precision}')

        areas, ramps, stairs, obstacles, spaces, altitudemarkers = self._collect_space(level, precision)
        areas.extend(unwrap_geom(door.geometry) for door in level.doors.all())

        areas_geom: Union[Polygon, MultiPolygon] = unary_union(areas)  # noqa
        obstacles_geom: Union[Polygon, MultiPolygon] = unary_union(obstacles)  # noqa
        ramps_geom: Union[Polygon, MultiPolygon] = unary_union(ramps)  # noqa

        obstacles_geom_prep = prepared.prep(obstacles_geom.buffer(precision, join_style=JOIN_STYLE.round, quad_segs=2))

        # collect cuts on this level
        stair_ramp_cuts = unary_union(tuple(chain(
            chain.from_iterable(
                chain((polygon.exterior, ), polygon.interiors)
                for polygon in chain.from_iterable(assert_multipolygon(ramp) for ramp in chain(ramps))
            ),
            chain.from_iterable(assert_multilinestring(s) for s in stairs),
        )))
        stair_ramp_cuts_prep = prepared.prep(stair_ramp_cuts)

        # noinspection PyTypeChecker
        cuts = list(chain(
            assert_multilinestring(stair_ramp_cuts),
            assert_multilinestring(unary_union(tuple(chain.from_iterable(
                chain((polygon.exterior, ), polygon.interiors)
                for polygon in chain.from_iterable(assert_multipolygon(obstacle) for obstacle in obstacles)
            ))))
        ))

        logger.info(f'    - Performing cuts...')

        cut_result = cut_polygons_with_lines(areas_geom, cuts)

        # divide cut result into accessible ares and obstacle areas
        logger.info(f'    - Processing cut result...')
        accessible_areas = BuildAltitudeAreaDict[int]()
        obstacle_areas: list[Union[Polygon, MultiPolygon]] = []
        for section in assert_multipolygon(cut_result):
            if obstacles_geom_prep.covers(section):
                obstacle_areas.append(section)
            else:
                accessible_areas[len(accessible_areas)] = BuildAltitudeArea(section)

        logger.info(f'    - {len(accessible_areas)} accessible areas, {len(obstacle_areas)} obstacle areas')

        # import matplotlib.pyplot as plt
        # ax = plt.axes([0.05, 0.05, 0.85, 0.85])  # [left, bottom, width, height]
        # from shapely.plotting import plot_polygon, plot_line
        # plot_polygon(areas_geom, ax, add_points=False, facecolor="#00000020", edgecolor="#00000000")
        # for cut in cuts:
        #     plot_line(cut, ax, add_points=False, color="#ff0000", linewidth=1)
        # for area in accessible_areas:
        #     plot_polygon(area, ax, add_points=False, facecolor="#0000ff50", edgecolor="#0000ff")
        # for area in obstacle_areas:
        #     plot_polygon(area, ax, add_points=False, facecolor="#009950", edgecolor="#009900")
        # plt.show()

        # prepare stuff for the next few steps
        from_i = len(self.areas)

        # join obstacle areas into accessible areas if they are only touching one
        obstacle_areas = self._join_trivial_obstacle_areas(accessible_areas, obstacle_areas)

        self._assign_spaces(spaces, accessible_areas, from_i)
        self._prepare_level_graph(accessible_areas, from_i)
        self._assign_altitudemarkers(accessible_areas, altitudemarkers, from_i, level.short_label)

        self.levels[level.pk] = AltitudeAreaBuilderLevel(
            level=level,
            areas=set(range(len(self.areas), len(self.areas) + len(accessible_areas))),
            ramps=ramps_geom,
            obstacles_areas=obstacle_areas,
            altitudemarkers=altitudemarkers,
        )
        self.areas.extend(accessible_areas.values())

        #import matplotlib.pyplot as plt
        #ax = plt.axes([0.05, 0.05, 0.85, 0.85])  # [left, bottom, width, height]
        #from shapely.plotting import plot_polygon, plot_line
        #plot_polygon(areas_geom, ax, add_points=False, facecolor="#00000020", edgecolor="#00000000")
        #for cut in cuts:
        #    plot_line(cut, ax, add_points=False, color="#ff0000", linewidth=1)
        #for area in enumerate(accessible_areas, ):
        #    plot_polygon(area, ax, add_points=False, facecolor="#0000ff50", edgecolor="#0000ff")
        # plt.show()

    """
    Interpolate Areas
    """

    def _interpolate_areas(self):
        # interpolate altitudes
        logger.info('- Interpolating altitudes...')

        areas_without_altitude = {i for i in range(len(self.areas)) if i not in self.area_altitudes}  # pragma: nocover
        csgraph = np.zeros((len(self.areas), len(self.areas)), dtype=bool)
        for i, j in self.area_connections:
            csgraph[i, j] = True
            csgraph[j, i] = True

        logger.info(f'  - {len(areas_without_altitude)} areas without altitude before')

        repeat = True
        from scipy.sparse.csgraph._shortest_path import dijkstra
        while repeat:
            repeat = False
            # noinspection PyTupleAssignmentBalance
            distances, predecessors = dijkstra(csgraph, directed=False, return_predecessors=True, unweighted=True)
            np_areas_with_altitude = np.array(tuple(self.area_altitudes), dtype=np.uint32)
            relevant_distances = distances[np_areas_with_altitude[:, None], np_areas_with_altitude]
            # noinspection PyTypeChecker
            for from_i, to_i in np.argwhere(np.logical_and(relevant_distances < np.inf, relevant_distances > 1)):
                from_area = int(np_areas_with_altitude[from_i])
                to_area = int(np_areas_with_altitude[to_i])
                if self.area_altitudes[from_area] == self.area_altitudes[to_area]:
                    continue

                path = [to_area]
                while path[-1] != from_area:
                    path.append(predecessors[from_area, path[-1]])

                from_altitude = self.area_altitudes[from_area]
                to_altitude = self.area_altitudes[to_area]
                delta_altitude = (to_altitude-from_altitude)/(len(path)-1)

                if set(path[1:-1]).difference(areas_without_altitude):
                    continue

                for i, area_id in enumerate(reversed(path[1:-1]), start=1):
                    self.area_altitudes[area_id] = round(from_altitude + (delta_altitude * i), 2)
                    areas_without_altitude.discard(area_id)

                for from_area, to_area in zip(path[:-1], path[1:]):
                    csgraph[from_area, to_area] = False
                    csgraph[to_area, from_area] = False

                repeat = True

        logger.info(f'  - now {len(areas_without_altitude)} areas without altitude')

        old_area_connections = self.area_connections
        area_connections: dict[int, set[int]] = defaultdict(set)
        for i, j in old_area_connections:
            area_connections[i].add(j)
            area_connections[j].add(i)

        logger.info(f'- Assigning non-interpolateable areas...')

        # remaining areas: copy altitude from connected areas if any
        done = False
        while not done:
            done = True
            for i in tuple(areas_without_altitude):
                connected_with_altitude = tuple(j for j in area_connections[i] if j in self.area_altitudes)
                if connected_with_altitude:
                    self.area_altitudes[i] = self.area_altitudes[next(iter(connected_with_altitude))]
                    areas_without_altitude.discard(i)
                    done = False

        # remaining areas which belong to a room that has an altitude somewhere
        for space_i, contained_areas in self.space_areas.items():
            contained_areas_with_altitude = contained_areas - areas_without_altitude
            contained_areas_without_altitude = contained_areas - contained_areas_with_altitude
            if contained_areas_with_altitude and contained_areas_without_altitude:
                logger.info(f"  - {len(contained_areas_without_altitude)} areas still to assign in Space #{space_i}")
                altitude_areas = BuildAltitudeAreaDict[float]()
                for i in contained_areas_with_altitude:
                    if altitude_areas.add(self.area_altitudes[i], self.areas[i].geometry):  # todo: without .geometry=
                        pass
                altitude_areas.merge_all()

                for i in contained_areas_without_altitude:
                    self.area_altitudes[i] = altitude_areas.closest_straight(self.areas[i].geometry)

                areas_without_altitude.difference_update(contained_areas_without_altitude)

    def _finalize_disconnected_areas(self, level: AltitudeAreaBuilderLevel):
        level_areas_without_altitude = set(level.areas) - set(self.area_altitudes)
        if level_areas_without_altitude:
            level_areas_with_altitude = set(level.areas) & set(self.area_altitudes)
            if level_areas_with_altitude:
                for altitude in level_areas_without_altitude:
                    match = min(level_areas_with_altitude,
                                key=lambda i: self.areas[i].geometry.distance(self.areas[altitude].geometry))
                    self.area_altitudes[altitude] = self.area_altitudes[match]
                    logger.warning(
                        f"    - Altitude area {self.areas[altitude].desc} in Level {level.level.short_label}, isn't "
                        f"connected to interpolated areas. Using altitude {self.area_altitudes[altitude]:.2f} m from "
                        f"closest area ({self.areas[match].geometry.distance(self.areas[altitude].geometry):.2f}m away)"
                    )
            else:
                logger.warning(f"    - No altitudes on Level {level.level.short_label}, "
                               f"defaulting to base_altitude for all areas on this level.")
                for altitude in level_areas_without_altitude:
                    self.area_altitudes[altitude] = float(level.level.base_altitude)

    def _split_areas_and_ramps(self, level: AltitudeAreaBuilderLevel):
        ramps_geom_prep = prepared.prep(level.ramps.buffer(1e-14, join_style=JOIN_STYLE.round, quad_segs=2))

        # detect ramps and non-ramps
        level.build_areas = BuildAltitudeAreaDict[float | frozenset[AltitudeAreaPoint]]()
        level.build_ramps = []
        for i in level.areas:
            if ramps_geom_prep.covers(self.areas[i].geometry):
                level.build_ramps.append(self.areas[i].geometry)
                continue
            level.build_areas.add(self.area_altitudes[i], self.areas[i].geometry)

        level.build_areas.merge_all()

    def _fill_ramps(self, level: AltitudeAreaBuilderLevel):
        # finalize ramps
        level.build_areas.keep_index()
        for i, ramp in enumerate(assert_multipolygon(unary_union(level.build_ramps))):  # noqa
            points: dict[tuple[float, float], AltitudeAreaPoint] = {}
            for altitude in level.build_areas.intersections(ramp):
                for linestring in assert_multilinestring(level.build_areas[altitude].geometry.intersection(ramp)):
                    points.update({  # pragma: nobranch
                        coords: AltitudeAreaPoint(coordinates=coords, altitude=altitude)
                        for coords in linestring.coords
                    })
            ramp_prep = prepared.prep(ramp)
            points.update({  # pragma: nobranch
                marker.geometry.coords: AltitudeAreaPoint(coordinates=marker.geometry.coords[0],
                                                          altitude=float(marker.altitude))
                for marker in level.altitudemarkers
                if ramp_prep.intersects(unwrap_geom(marker.geometry))
            })
            # todo: make sure the points are all inside the ramp / touching the ramp
            unique_altitudes = set(p.altitude for p in points.values())
            if len(unique_altitudes) >= 2:
                level.build_areas[frozenset(points.values())] = BuildAltitudeArea(ramp)
            else:
                if unique_altitudes:
                    logger.warning(f'      - Ramp in {ramp.representative_point()} has only altitude '
                                   f'{next(iter(unique_altitudes))}, thus not a ramp!')
                    altitude = next(iter(unique_altitudes))
                else:
                    logger.warning(f'      - Ramp in {ramp.representative_point()} has no altitude, defaulting to '
                                   f'level\'s base altitude!')
                    altitude = float(level.level.base_altitude)

                level.build_areas.add(altitude, ramp)

        level.build_areas.lose_index()
        level.build_areas.merge_all()

    def _assign_remaining_obstacles(self, level: AltitudeAreaBuilderLevel):
        remaining_obstacle_areas = level.obstacles_areas
        done = False
        while not done and remaining_obstacle_areas:
            done = True
            level.build_areas.keep_index()
            new_remaining_obstacle_areas: list[Union[Polygon, MultiPolygon]] = []
            for obstacle in remaining_obstacle_areas:
                matched_altitude: float | None = max((
                    altitude for altitude in level.build_areas.touches_in_line(obstacle)
                    if isinstance(altitude, float)
                ), default=None)  # todo: interpolate here
                if matched_altitude is not None:
                    level.build_areas[matched_altitude].add(obstacle)
                    done = False
                else:
                    new_remaining_obstacle_areas.append(obstacle)

            remaining_obstacle_areas = new_remaining_obstacle_areas
            level.build_areas.merge_all()
            level.build_areas.lose_index()

        for obstacle in remaining_obstacle_areas:
            level.build_areas[level.build_areas.closest_straight(obstacle)].add(obstacle)

        level.build_areas.merge_all()

    def _save_level(self, level: AltitudeAreaBuilderLevel) -> CreationResult:
        result = CreationResult()

        # normalize
        this_areas: dict[float | frozenset[AltitudeAreaPoint], BaseGeometry] = {
            altitude: geom for altitude, geom in (
                (altitude, snap_to_grid_and_fully_normalized(area.geometry))
                for altitude, area in level.build_areas.items()
            ) if not geom.is_empty
        }
        this_areas: dict[float | frozenset[AltitudeAreaPoint], Union[Polygon, MultiPolygon]]

        logger.info(f"    - {len(this_areas)} altitude areas on this level")

        # find matching areas
        old_areas_lookup: AltitudeAreaLookup = defaultdict(dict)

        for area in level.level.altitudeareas.all():
            old_areas_lookup[
                float(area.altitude) if area.altitude is not None else frozenset(area.points)
            ][snap_to_grid_and_fully_normalized(unwrap_geom(area.geometry))] = area

        done_areas = set()

        # find exactly matching areas
        for altitude, geom in this_areas.items():
            old_area = old_areas_lookup.get(altitude, {}).pop(geom, None)
            if old_area is not None:
                done_areas.add(altitude)

        # find overlapping areas with same altitude
        for altitude, geom in this_areas.items():
            if altitude in done_areas:
                continue
            geom_prep = prepared.prep(geom)
            match_geom, match_area = max(
                [(geom, i) for geom, i in old_areas_lookup.get(altitude, {}).items() if geom_prep.overlaps(geom)],
                key=lambda other: other[0].intersection(geom).area,
                default=(None, None)
            )
            if match_geom is not None:
                result.modified += 1
                old_areas_lookup.get(altitude, {}).pop(match_geom, None)
                match_area.geometry = geom
                match_area.save()
                done_areas.add(altitude)

        for altitudearea in chain.from_iterable(items.values() for items in old_areas_lookup.values()):
            altitudearea.delete()
            result.deleted += 1

        for altitude, geom in this_areas.items():
            if altitude in done_areas:
                continue
            obj = AltitudeArea(
                level_id=level.level.pk,
                geometry=geom,
                altitude=altitude if isinstance(altitude, float) else None,
                points=list(altitude) if not isinstance(altitude, float) else None,
            )
            obj.save()
            result.created += 1

        return result

    def _finalize_level(self, level: AltitudeAreaBuilderLevel) -> CreationResult:
        logger.info(f'  - Level {level.level.short_label}')

        self._finalize_disconnected_areas(level)

        logger.info(f'    - Processing ramps...')
        self._split_areas_and_ramps(level)
        self._fill_ramps(level)

        logger.info(f'    - Processing obstacles...')
        self._assign_remaining_obstacles(level)

        logger.info(f'    - Matching and saving...')
        return self._save_level(level)

    def _build(self):
        # collect location areas
        """all_areas: list[Union[Polygon, MultiPolygon]] = []
        area_connections: list[tuple[int, int]] = []
        area_altitudes: dict[int, float] = {}
        level_areas: dict[int, set[int]] = {}
        level_ramps: dict[int, Union[Polygon, MultiPolygon, GeometryCollection]] = {}
        level_obstacles_areas: dict[int, list[Union[Polygon, MultiPolygon]]] = {}
        from c3nav.mapdata.models import AltitudeMarker
        level_altitudemarkers: dict[int, list[AltitudeMarker]] = {}

        space_areas: dict[int, set[int]] = defaultdict(set)  # all non-ramp altitude areas present in the given space
        """
        levels = Level.objects.prefetch_related('buildings', 'doors', 'spaces', 'spaces__columns',
                                                'spaces__obstacles', 'spaces__lineobstacles', 'spaces__holes',
                                                'spaces__stairs', 'spaces__ramps',
                                                'spaces__altitudemarkers__groundaltitude')

        starttime = time.time()
        logger.info('- Collecting levels...')

        for level in levels:
            self._collect_level(level)

        self._interpolate_areas()

        logger.info(f'- Finalizing level altitude areas...')

        result = CreationResult()

        for level in self.levels.values():
            result += self._finalize_level(level)

        logger.info(_('%d altitude areas built (took %.2f seconds).') % (result.created + result.modified,
                                                                         time.time() - starttime))
        logger.info(_('%(num_modified)d modified, %(num_deleted)d deleted, %(num_created)d created.') %
                    {'num_modified': result.modified, 'num_deleted': result.deleted, 'num_created': result.created})


def recalculate_altitudeareas():
    AltitudeAreaBuilder.build()