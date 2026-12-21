import math
from collections import namedtuple
from itertools import chain
from typing import List, Union, overload, Iterable

import matplotlib.pyplot as plt
import numpy as np
from django.utils.functional import cached_property
from shapely import prepared, simplify, set_precision, normalize, line_merge, make_valid
from shapely.geometry import GeometryCollection, LinearRing, LineString, MultiLineString, MultiPolygon, Point, Polygon, \
    JOIN_STYLE
from shapely.geometry import mapping as shapely_mapping
from shapely.geometry import shape as shapely_shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import polygonize, unary_union
from shapely.plotting import plot_polygon


class WrappedGeometry():
    wrapped_geojson = None

    def __init__(self, geojson):
        self.wrapped_geojson = geojson

    @cached_property
    def wrapped_geom(self):
        if not self.wrapped_geojson or not self.wrapped_geojson['coordinates']:
            return GeometryCollection()
        return shapely_shape(self.wrapped_geojson)

    def __getattr__(self, name):
        return getattr(self.wrapped_geom, name)

    @property
    def __class__(self):
        return self.wrapped_geom.__class__

    def __reduce__(self):
        return WrappedGeometry, (self.wrapped_geojson, )


def unwrap_geom(geometry):
    return geometry.wrapped_geom if isinstance(geometry, WrappedGeometry) else geometry


def smart_mapping(geometry):
    if hasattr(geometry, 'wrapped_geojson'):
        return geometry.wrapped_geojson
    return shapely_mapping(geometry)


def clean_geometry(geometry):
    """
    if the given geometry is a Polygon and invalid, try to make it valid if it results in a Polygon (not MultiPolygon)
    """
    if geometry.is_valid:
        return geometry

    if isinstance(geometry, Polygon):
        return geometry.buffer(0)

    return geometry


def assert_multipolygon(geometry: Polygon | MultiPolygon | GeometryCollection) -> list[Polygon]:
    """
    given a Polygon or a MultiPolygon, return a list of Polygons
    :param geometry: a Polygon or a MultiPolygon
    :return: a list of Polygons
    """
    if not isinstance(geometry, BaseGeometry):
        geometry = GeometryCollection(tuple(geometry))
    if geometry.is_empty:
        return []
    if isinstance(geometry, Polygon):
        return [geometry]
    if not hasattr(geometry, "geoms"):
        return []
    return [geom for geom in geometry.geoms if isinstance(geom, Polygon)]


def assert_multilinestring(geometry: LineString | MultiLineString | GeometryCollection) -> list[LineString]:
    """
    given a LineString or MultiLineString, return a list of LineStrings
    :param geometry: a LineString or a MultiLineString
    :return: a list of LineStrings
    """
    if not isinstance(geometry, BaseGeometry):
        geometry = GeometryCollection(tuple(geometry))
    if geometry.is_empty:
        return []
    if isinstance(geometry, LineString):
        return [geometry]
    if not hasattr(geometry, "geoms"):
        return []
    return [geom for geom in geometry.geoms if isinstance(geom, LineString)]


def good_representative_point(geometry):
    if isinstance(geometry, Point):
        return geometry
    c = geometry.centroid
    if not isinstance(geometry, (Polygon, MultiPolygon)):
        return geometry.representative_point()
    for polygon in assert_multipolygon(geometry):
        if Polygon(polygon.exterior.coords).contains(c):
            return c
    x1, y1, x2, y2 = geometry.bounds
    lines = (tuple(assert_multilinestring(LineString(((x1, c.y), (x2, c.y))).intersection(unwrap_geom(geometry)))) +
             tuple(assert_multilinestring(LineString(((c.x, y1), (c.x, y2))).intersection(unwrap_geom(geometry)))))
    return min(lines, key=lambda line: (line.distance(c), line.length),
               default=geometry.representative_point()).centroid


def plot_geometry(geom, title=None, bounds=None):
    # these imports live here so they are only imported when needed
    import matplotlib.pyplot as plt
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path

    fig = plt.figure()
    axes = fig.add_subplot(111)
    if bounds is None:
        bounds = geom.bounds
    axes.set_xlim(bounds[0], bounds[2])
    axes.set_ylim(bounds[1], bounds[3])
    verts = []
    codes = []
    if not isinstance(geom, (tuple, list)):
        geom = assert_multipolygon(geom)
    else:
        geom = tuple(chain(*(assert_multipolygon(g) for g in geom)))
    for polygon in geom:
        for ring in chain([polygon.exterior], polygon.interiors):
            verts.extend(ring.coords)
            codes.append(Path.MOVETO)
            codes.extend((Path.LINETO,) * len(ring.coords))
            verts.append(verts[-1])

    if title is not None:
        plt.title(title)

    path = Path(verts, codes)
    patch = PathPatch(path)
    axes.add_patch(patch)
    plt.show()


def get_rings(geometry):
    if isinstance(geometry, Polygon):
        return chain((geometry.exterior, ), geometry.interiors)
    try:
        geoms = geometry.geoms
    except AttributeError:
        pass
    else:
        return chain(*(get_rings(geom) for geom in geoms))

    if isinstance(geometry, LinearRing):
        return (geometry, )

    return ()


cutpoint = namedtuple('cutpoint', ('point', 'polygon', 'ring'))


def cut_line_with_point(line: LineString, point: Point):
    distance = line.project(point)
    if distance <= 0 or distance >= line.length:
        return line,
    pointlist = [(point.x, point.y)]
    subdistance = 0
    last = None
    for i, p in enumerate(line.coords):
        if last is not None:
            subdistance += ((p[0]-last[0])**2 + (p[1]-last[1])**2)**0.5
        last = p
        if subdistance >= distance:
            return (LineString(line.coords[:i] + pointlist),
                    LineString(pointlist + line.coords[i+(1 if subdistance == distance else 0):]))


def calculate_precision(geometry: BaseGeometry):
    if geometry.is_empty:
        return 10 ** -12
    # this used to be -14 but -12 might be needed. before lowering it more, reevaluate this code please
    return 10 ** (-12 + int(math.ceil(math.log10(max((abs(i) for i in geometry.bounds), default=1)))))


def _remove_redundant_points_coords_linearring(ring: LinearRing) -> list[tuple[float, ...]]:
    coords = tuple(ring.coords)
    if coords[0] == coords[-1]:
        coords = coords[:-1]
    if len(coords) < 3:
        return list(coords)
    new_coords = []
    for i in range(len(coords)):
        if not ((coords[i][0] == coords[i-1][0] and coords[i-1][0] == coords[i-2][0]) or
                (coords[i][1] == coords[i-1][1] and coords[i-1][1] == coords[i-2][1])):
            new_coords.append(coords[i-1])
    return new_coords


def _remove_redundant_points_coords_linestring(ring: LineString) -> list[tuple[float, ...]]:
    coords = tuple(ring.coords)
    if len(coords) < 3:
        return list(coords)
    new_coords = [coords[0]]
    for i in range(1, len(coords)-1):
        if not ((coords[i-1][0] == coords[i][0] and coords[i][0] == coords[i+1][0]) or
                (coords[i-1][1] == coords[i][1] and coords[i][1] == coords[i+1][1])):
            new_coords.append(coords[i])
    new_coords.append(coords[-1])
    return new_coords


def remove_redundant_points_polygon(polygon: Polygon) -> Polygon:
    polygon = simplify(polygon, tolerance=0)
    return Polygon(
        _remove_redundant_points_coords_linearring(polygon.exterior),
        [_remove_redundant_points_coords_linearring(interior) for interior in polygon.interiors],
    )


def remove_redundant_points_linestring(line: LineString) -> LineString:
    line = simplify(line, tolerance=0)
    return LineString(_remove_redundant_points_coords_linestring(line))


def remove_redundent_points[T: BaseGeometry](geometry: T) -> T:
    match geometry:
        case LineString():
            return remove_redundant_points_linestring(geometry)
        case MultiLineString():
            return MultiLineString(remove_redundant_points_linestring(geom) for geom in geometry.geoms)
        case Polygon():
            return remove_redundant_points_polygon(geometry)
        case MultiPolygon():
            return MultiPolygon(remove_redundant_points_polygon(geom) for geom in geometry.geoms)
        case GeometryCollection():
            return GeometryCollection(remove_redundent_points(geom) for geom in geometry.geoms)
        case _:
            raise ValueError(f"Unsupported geometry for remove_redundant_points: {geometry}")


def cut_polygons_with_lines(polygon: Union[Polygon, MultiPolygon, GeometryCollection],
                            lines: list[LineString]) -> tuple[Union[Polygon, MultiPolygon], ...]:
    precision = calculate_precision(polygon)
    polygon_prep = prepared.prep(polygon.buffer(precision, join_style=JOIN_STYLE.round, quad_segs=2))
    polygons = []
    holes = []
    for item in polygonize([
        line for line in assert_multilinestring(unary_union(line_merge((  # noqa
            *chain.from_iterable((p.exterior, *p.interiors) for p in assert_multipolygon(polygon)),
            *lines,
        ))))
        if polygon_prep.covers(line)
    ]):
        if polygon_prep.covers(item):
            polygons.append(item)
        else:
            holes.append(item)

    polygons_prep = [prepared.prep(polygon.buffer(precision*2, join_style=JOIN_STYLE.round, quad_segs=2))
                     for polygon in polygons]
    return tuple(
        remove_redundant_points_polygon(
            polygon.difference(unary_union([hole for hole in holes if polygons_prep[i].covers(hole)])),
        ) for i, polygon in enumerate(polygons)
    )


def clean_cut_polygon(polygon: Polygon) -> Polygon:
    interiors = []
    interiors.extend(cut_ring(polygon.exterior))
    exteriors = [(i, ring) for (i, ring) in enumerate(interiors) if ring.is_ccw]

    if len(exteriors) != 1:
        raise ValueError('Invalid cut polygon!')
    exterior = interiors[exteriors[0][0]]
    interiors.pop(exteriors[0][0])

    for ring in polygon.interiors:
        interiors.extend(cut_ring(ring))

    return Polygon(exterior, interiors)


def cut_ring(ring: LinearRing) -> List[LinearRing]:
    """
    Cuts a Linearring into multiple linearrings. Useful if the ring intersects with itself.
    An 8-ring would be split into it's two circles for example.
    """
    rings = []
    new_ring = []
    # noinspection PyPropertyAccess
    for point in ring.coords:
        try:
            # check if this point is already part of the ring
            index = new_ring.index(point)
        except ValueError:
            # if not, append it
            new_ring.append(point)
            continue

        # if yes, we got a loop, add it to the result and remove it from new_ring.
        if len(new_ring) > 2+index:
            rings.append(LinearRing(new_ring[index:]+[point]))
        new_ring = new_ring[:index+1]

    return rings


def get_line_of_sight(point: Point, polygon: Polygon | MultiPolygon, plot=False) -> Polygon | None:
    if not point.intersects(polygon):
        return None
    # todo: support for holes
    beacon_coords = point.coords[0]
    all_coords = frozenset(
        chain.from_iterable(ring.coords for ring in chain.from_iterable(
            (polygon.exterior, *polygon.interiors)
            for polygon in assert_multipolygon(polygon)
        ))
    )

    if plot:
        fig, ax = plt.subplots()
        plot_polygon(polygon, ax=ax, facecolor=(0, 0, 0, 0.1), add_points=False, linewidth=0)

    coords = []
    last_angle = None
    for angle, length, coord in sorted(
        (
            math.atan2(beacon_coords[0] - x, beacon_coords[1] - y),
            np.linalg.norm((beacon_coords[0] -x, beacon_coords[1] - y)),
            (x, y)
        )
        for x, y in all_coords if not polygon.crosses(LineString((beacon_coords, (x, y)))
    )):
        if last_angle == angle:
            continue
        last_angle = angle
        try:
            ray = next(iter(
                segment for segment in assert_multilinestring(LineString((
                    coord,
                    (coord[0]-math.sin(angle)*5000, coord[1]-math.cos(angle)*5000)
                )).intersection(polygon))
                if coord in segment.coords
            ))
        except (StopIteration, AttributeError):
            coords.append((coord, None))
        else:
            ray_end_coord = next(iter(c for c in ray.coords if c != coord))
            coords.append((ray_end_coord, coord))

    final_coords = []
    last_outer = coords[-1][0]
    for outer, inner in coords:
        if inner is None:
            final_coords.append(outer)
            last_outer = outer
        elif polygon.buffer(-0.005).crosses(LineString((last_outer, outer))):
            final_coords.append(inner)
            final_coords.append(outer)
            last_outer = outer
        else:
            final_coords.append(outer)
            final_coords.append(inner)
            last_outer = inner
        if inner is not None:
            linestring = LineString((last_outer, outer))
            if plot:
                ax.plot(*zip(*linestring.coords), linewidth=1, color='blue')

    polygon = Polygon(final_coords)
    if plot:
        plot_polygon(polygon, ax=ax, facecolor=(1, 0.9, 0.9, 0.8), add_points=False, linewidth=0)
        ax.scatter(x=[point.x], y=[point.y], c="red", s=30)
        plt.show()
    return polygon


@overload
def snap_to_grid_and_fully_normalized(geom: Union[Polygon, MultiPolygon]) -> Union[Polygon, MultiPolygon]:
    pass


@overload
def snap_to_grid_and_fully_normalized(geom: Union[LineString, MultiLineString]) -> Union[LineString, MultiLineString]:
    pass


@overload
def snap_to_grid_and_fully_normalized(geom: GeometryCollection) -> GeometryCollection:
    pass


def snap_to_grid_and_fully_normalized(geom: BaseGeometry) -> BaseGeometry:
    match geom:
        case MultiLineString() | LineString():
            for i in range(10):
                new_geom = normalize(unary_union(tuple(
                    remove_redundant_points_linestring(LineString(_snap_to_grid_coords(linestring.coords)))
                    for linestring in assert_multilinestring(set_precision(set_precision(geom, 0.01), 0))
                )))
                if new_geom == geom:  # todo: can we shorten this?
                    break
                geom = new_geom
            return geom
        case Polygon() | MultiPolygon():
            for i in range(10):
                new_geom = normalize(unary_union(tuple(
                    remove_redundant_points_polygon(_snap_to_grid_polygon(polygon))
                    for polygon in assert_multipolygon(set_precision(set_precision(geom, 0.01), 0))
                )))
                if new_geom == geom:
                    break
                geom = new_geom
            else:
                raise ValueError
            return geom
        case Point():
            return Point(round(geom.x, 2), round(geom.y, 2))
        case GeometryCollection():
            return GeometryCollection(tuple(snap_to_grid_and_fully_normalized(g) for g in geom.geoms))
        case _:
            raise ValueError(f"Unsupported geometry for snap_to_grid_and_fully_normalized: {geom}")


def _snap_to_grid_coords(coords: Iterable[tuple[float, float]]) -> tuple[tuple[float, float], ...]:
    return tuple((round(x, 2), round(y, 2)) for x, y in coords)


def _snap_to_grid_polygon(polygon: Polygon) -> Polygon:
    return make_valid(Polygon(  # noqa
        _snap_to_grid_coords(polygon.exterior.coords),
        tuple(_snap_to_grid_coords(interior.coords) for interior in polygon.interiors),
    ))


def _snap_to_grid_point(point: Point) -> Point:
    return Point(round(point.x, 2), round(point.y, 2))
