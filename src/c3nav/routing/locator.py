from __future__ import annotations

import bisect
import operator
import pickle
import time
from collections import Counter, defaultdict
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cached_property, reduce
from itertools import chain, combinations
from operator import itemgetter
from typing import Annotated, NamedTuple, Union, Iterable, cast, Literal, overload
from typing import Optional, Self, Sequence, TypeAlias
from uuid import UUID

import matplotlib.pyplot as plt
import numpy as np
from annotated_types import Lt
from django.conf import settings
from numpy.typing import NDArray
from pydantic.types import NonNegativeInt
from pydantic_extra_types.mac_address import MacAddress
from shapely import Point, prepared, Polygon, MultiPolygon, MultiPoint
from shapely import voronoi_polygons
from shapely.geometry import box
from shapely.ops import nearest_points, unary_union
from shapely.plotting import plot_polygon

from c3nav.mapdata.models import MapUpdate, Space, Level
from c3nav.mapdata.models.geometry.space import AutoBeaconMeasurement, BeaconMeasurement, RangingBeacon
from c3nav.mapdata.utils.cache.stats import increment_cache_key
from c3nav.mapdata.utils.geometry import unwrap_geom, assert_multipolygon, get_line_of_sight, \
    good_representative_point
from c3nav.mapdata.utils.index import Index
from c3nav.mapdata.utils.locations import CustomLocation
from c3nav.mapdata.utils.placement import PointPlacementHelper
from c3nav.mesh.utils import get_nodes_and_ranging_beacons
from c3nav.routing.router import Router, RouterSpace
from c3nav.routing.schemas import LocateWifiPeerSchema, BeaconMeasurementDataSchema, LocateIBeaconPeerSchema, \
    RangePeerSchema
from c3nav.routing.utils.z_convex_volume import ZConvexVolume

try:
    from asgiref.local import Locala as LocalContext
except ImportError:
    from threading import local as LocalContext


class WifiBSSIDIdentifier(NamedTuple):
    bssid: MacAddress


class WifiAPNameIdentifier(NamedTuple):
    ap_name: str


class IBeaconIdentifier(NamedTuple):
    uuid: UUID
    major: Annotated[NonNegativeInt, Lt(2 ** 16)]
    minor: Annotated[NonNegativeInt, Lt(2 ** 16)]


@dataclass
class WifiBSSIDData:
    frequencies: list[int] = field(default_factory=list)    # todo: this should be real time, not in here
    supports80211mc: bool = False


PeerIdentifier = Union[
    WifiBSSIDIdentifier,
    WifiAPNameIdentifier,
    IBeaconIdentifier,
]


@dataclass
class RangeLocateKnobs:
    factor0: float = 1
    factor0start: float = 30
    factor1start: float = 75
    factor1: float = 0.3
    factor2start: float = 77
    factor2: float = 0.3

    too_far_inaccuracy0: float = -500
    too_far_inaccuracy1: float = -200
    too_far_threshold: float = 1000
    too_far_penalty: float = 100

    must_be_in_penalty: float = 100
    close_to_penalty: float = 1000

    target_accept_rate: float = 0.407
    stepwise_factor: float = 0.511
    stepsize: float = 2129

    LIMITS = (
        (0, 2),
        (-20, 50),
        (0, 100),
        (0, 2),
        (50, 150),
        (0, 2),

        (-1000, 500),
        (-1000, 500),
        (0, 2000),
        (1, 10000),

        (1, 1000),
        (1, 1000),

        (0.01, 0.99),
        (0.01, 0.99),
        (900, 4000),
    )

    def is_valid(self):
        return (
            (self.factor0start < self.factor1start < self.factor2start)
        )


@dataclass
class LocatorPeer:
    wifi_bssids: dict[MacAddress, WifiBSSIDData] = field(default_factory=dict)
    ap_name: str | None = None
    ibeacon: IBeaconIdentifier | None = None

    xyz: Optional[tuple[int, int, int]] = None
    space_id: Optional[int] = None
    supports80211mc: bool = False
    seen_with: Counter = field(default_factory=Counter)
    seen_with_with: dict[int, Counter] = field(default_factory=lambda: defaultdict(Counter))
    line_of_sight_area: LineOfSightArea = None
    extended_line_of_sight_area: LineOfSightArea = None

    @cached_property
    def suggestion(self) -> RangePeerSchema | None:
        for bssid, data in self.wifi_bssids.items():
            if data.supports80211mc:
                return RangePeerSchema(
                    # todo: improve suggestions
                    bssid=bssid,
                    frequencies=data.frequencies,
                )
        return None


@dataclass
class ScanDataValue:
    rssi: Optional[int] = None
    ibeacon_range: Optional[float] = None
    distance: Optional[float] = None
    distance_sd: Optional[float] = None

    @classmethod
    def average(cls, items: Sequence[Self]):
        rssi = [item.rssi for item in items if item.rssi]
        ibeacon_range = [item.ibeacon_range for item in items if item.ibeacon_range is not None]
        distance = [item.distance for item in items if item.distance is not None]
        distance_sd = [item.distance_sd for item in items if item.distance_sd is not None]  # pretty sure this is wrong
        return cls(
            rssi=(sum(rssi)//len(rssi)) if rssi else None,
            ibeacon_range=(sum(ibeacon_range) // len(ibeacon_range)) if ibeacon_range else None,
            distance=(sum(distance)/len(distance)) if distance else None,
            distance_sd=(sum(distance_sd) / len(distance_sd)) if distance_sd else None,
        )


ScanData: TypeAlias = dict[int, ScanDataValue]


@dataclass
class LocatorPoint:
    x: float
    y: float
    values: ScanData


@dataclass
class RawRangeLocatorResult:
    np_peer_ids: np.typing.NDArray
    np_ranges: np.typing.NDArray
    dimensions: Literal[2, 3]
    xyz: tuple[int, int, int]
    precision: float
    space: RouterSpace | None = None
    volume: ZConvexVolume | None = None


class LocatorResult(NamedTuple):
    location: Optional[CustomLocation]
    suggested_peers: list[RangePeerSchema]
    precision: Optional[float] = None
    analysis: Optional[list[str]] = None


@dataclass
class RealSpace:
    geometry: Polygon
    extended_geometry: Polygon | Polygon
    space_ids: set[int]
    extend_to: set[tuple[int, int]]

    @cached_property
    def geometry_prep(self):
        return prepared.prep(self.geometry)

    @cached_property
    def extended_geometry_prep(self):
        return prepared.prep(self.extended_geometry)

    def __getstate__(self):
        result = self.__dict__.copy()
        result.pop('geometry_prep', None)
        result.pop('extended_geometry_prep', None)
        return result


@dataclass
class LineOfSightArea:
    geometry: Polygon | MultiPolygon
    space_ids: frozenset[int]

    @cached_property
    def geometry_prep(self):
        return prepared.prep(self.geometry)

    @cached_property
    def base_points(self):
        return tuple(good_representative_point(polygon) for polygon in assert_multipolygon(self.geometry))

    def __getstate__(self):
        result = self.__dict__.copy()
        result.pop('geometry_prep', None)
        return result


@dataclass
class Locator:
    peers: list[LocatorPeer] = field(default_factory=list)
    peer_lookup: dict[PeerIdentifier, int] = field(default_factory=dict)
    xyz: NDArray = field(default_factory=(lambda: np.empty((0,))))
    spaces: dict[int, "LocatorSpace"] = field(default_factory=dict)
    placement_helper: Optional[PointPlacementHelper] = None
    peers_with_80211mc: frozenset[int] = field(default_factory=frozenset)
    initial_80211mc_peers: list[int] = field(default_factory=list)
    real_spaces_by_level: dict[int, list[RealSpace]] = field(default_factory=dict)
    space_to_real_space: dict[int, tuple[tuple[int, int], ...]] = field(default_factory=dict)

    space_ids: tuple[int, ...] = field(default=())
    peer_space_distances: NDArray = field(default_factory=(lambda: np.empty((0,0,0))))

    @cached_property
    def initial_suggested_peers(self) -> list[RangePeerSchema]:
        return list(filter(None, (self.peers[peer_id].suggestion for peer_id in self.initial_80211mc_peers)))

    @classmethod
    def rebuild(cls, update, router):
        locator = cls()
        locator._rebuild(router)
        pickle.dump(locator, open(cls.build_filename(update), 'wb'))
        return locator

    def get_beacon_line_of_sight(self, beacon: RangingBeacon, real_space, plot=False):
        line_of_sight = get_line_of_sight(unwrap_geom(beacon.geometry), real_space, plot=plot)
        if line_of_sight is None:
            # todo: show warnigns for this stuff somewhere
            print("beacon outside space!", beacon, beacon.space.title)
            #fix, ax = plt.subplots()
            #plot_polygon(real_space, ax=ax, facecolor=(0, 0, 0, 0.6), add_points=False, linewidth=0)
            #ax.scatter(x=[beacon.geometry.x], y=[beacon.geometry.y], c="red", s=30)
            #plt.show()
            return real_space

        return line_of_sight

    def _rebuild(self, router):
        calculated = get_nodes_and_ranging_beacons()

        # get ranging bssids first
        measurements = list(chain(AutoBeaconMeasurement.objects.order_by('-datetime'),
                                  BeaconMeasurement.objects.order_by('-pk')))
        ranging_bssids: set[str] = set()
        for m in measurements:
            for item in chain.from_iterable(m.data.wifi):
                if item.distance is not None:
                    ranging_bssids.add(item.bssid.lower())

        self.space_to_real_space = {}
        self.real_spaces_by_level = {}
        accessible_geom_by_level = {}
        for level in Level.objects.prefetch_related("doors", "buildings", "spaces__columns", "spaces__holes"):
            buildings_geom = unary_union(tuple(unwrap_geom(building.geometry) for building in level.buildings.all()))
            level_real_spaces_geom = []
            level_accessible_geom = []
            for space in level.spaces.all():
                space_geom = space.geometry.difference(unary_union((
                    *(unwrap_geom(column.geometry) for column in space.columns.all()
                      if column.access_restriction_id is None),
                    *((buildings_geom,) if space.outside else ()),
                )))
                space_accessible_geom = space_geom.difference(unary_union(tuple(
                    unwrap_geom(hole.geometry) for hole in space.holes.all()
                )))
                level_real_spaces_geom.append(space_geom)
                level_accessible_geom.append(space_accessible_geom)

            level_accessible_geom.extend(unwrap_geom(door.geometry) for door in level.doors.all())

            level_real_spaces_geom = unary_union(level_real_spaces_geom)
            accessible_geom_by_level[level.pk] = unary_union(level_accessible_geom)

            index = Index()
            self.real_spaces_by_level[level.pk] = level_real_spaces = []
            for i, real_space in enumerate(assert_multipolygon(level_real_spaces_geom)):
                index.insert(i, real_space)
                level_real_spaces.append(RealSpace(
                    geometry=real_space,
                    extended_geometry=real_space,
                    space_ids=set(),
                    extend_to=set(),
                ))

            level_real_spaces_buffered = [rs.geometry.buffer(0.5, quad_segs=8) for rs in level_real_spaces]
            for i, real_space in enumerate(level_real_spaces):
                real_space_buffered = level_real_spaces_buffered[i]
                for j in index.intersection(level_real_spaces_buffered[i]):
                    other_real_space = cast(RealSpace, level_real_spaces[j])
                    if j > i and other_real_space.geometry_prep.intersects(real_space_buffered):
                        real_space.extend_to.add((level.pk, j))
                        other_real_space.extend_to.add((level.pk, i))
                if real_space.extend_to:
                    real_space.extended_geometry = unary_union((
                        real_space_buffered,
                        *(level_real_spaces_buffered[real_space_i] for level_id, real_space_i in real_space.extend_to
                          if level_id == level.pk),  # todo: multi-level-support
                    ))

            for space in level.spaces.all():
                space_real_space: list[tuple[int, int]] = []
                for i, real_space in enumerate(level_real_spaces):
                    if real_space.geometry_prep.intersects(unwrap_geom(space.geometry)):
                        space_real_space.append((space.level.pk, i))
                        real_space.space_ids.add(space.pk)
                self.space_to_real_space[space.pk] = tuple(space_real_space)

        full_real_space_by_level = {
            level_id: unary_union(tuple(real_space.geometry for real_space in real_spaces))
            for level_id, real_spaces in self.real_spaces_by_level.items()
        }

        # go through beacons, create peers
        beacon_to_peer_ids = {}
        for beacon in calculated.beacons.values():
            xyz = self.get_beacon_xyz(beacon, router)

            beacon_peer_ids = []
            peer_id = self.get_peer_id(*self.get_beacon_identifiers(beacon), create=True)
            beacon_peer_ids.append(peer_id)
            peer = self.peers[peer_id]
            peer.xyz = xyz
            for bssid, data in peer.wifi_bssids.items():
                if bssid in ranging_bssids:
                    data.supports80211mc = True
            self.peers[peer_id].space_id = beacon.space_id
            beacon_to_peer_ids[beacon.pk] = tuple(beacon_peer_ids)
        self.xyz = np.array(tuple(peer.xyz for peer in self.peers))

        # assign beacons to real_spaces
        beacon_to_real_space = {}
        covered_real_space_by_level = {}
        for beacon in calculated.beacons.values():
            beacon_buffered = beacon.geometry.buffer(50)
            real_spaces_i = self.space_to_real_space[beacon.space_id]
            for level_id, real_space_i in real_spaces_i:
                real_space = self.real_spaces_by_level[level_id][real_space_i]
                if real_space.geometry_prep.intersects(unwrap_geom(beacon.geometry)):
                    beacon_to_real_space[beacon.pk] = (level_id, real_space_i)
                    covered_real_space_by_level.setdefault(level_id, []).append(real_space.geometry.intersection(
                        beacon_buffered
                    ))
                    break
            else:
                covered_real_space_by_level.setdefault(beacon.space.level_id, []).append(
                    beacon.space.geometry.intersection(beacon_buffered)
                )
                beacon_to_real_space[beacon.pk] = None

        covered_real_space_by_level = {
            level_id: unary_union(areas).buffer(0.62, quad_segs=8) for level_id, areas in covered_real_space_by_level.items()
        }
        # for level_id, real_space in covered_real_space_by_level.items():
        #     print("covered_real_space", level_id)
        #     fig, ax = plt.subplots()
        #     for polygon in assert_multipolygon(real_space):
        #         plot_polygon(polygon, ax=ax, facecolor=(0, 0, 0, 0.1), add_points=False, linewidth=0)
        #     plt.show()

        # line of sight for each beacon
        for beacon in calculated.beacons.values():
            real_space_i = beacon_to_real_space[beacon.pk]
            if real_space_i is not None:
                real_space = self.real_spaces_by_level[real_space_i[0]][real_space_i[1]]
                area = self.get_beacon_line_of_sight(beacon, real_space.geometry).intersection(
                    accessible_geom_by_level[real_space_i[0]]
                )
                line_of_sight_area = LineOfSightArea(
                    geometry=area,
                    space_ids=frozenset(
                        space_id for space_id in real_space.space_ids
                        if router.spaces[space_id].geometry_prep.intersects(area)
                    )
                )
            else:
                line_of_sight_area = LineOfSightArea(
                    geometry=unwrap_geom(beacon.space.geometry),
                    space_ids=frozenset((beacon.space_id, )),
                )

            for peer_id in beacon_to_peer_ids[beacon.pk]:
                self.peers[peer_id].line_of_sight_area = line_of_sight_area
        print("\n")

        # extended line of sight for each beacon
        # go through beacons, create peers
        for beacon in calculated.beacons.values():
            real_space_i = beacon_to_real_space[beacon.pk]
            extended_line_of_sight_area = None
            if real_space_i is not None:
                level_id = real_space_i[0]
                real_space = self.real_spaces_by_level[level_id][real_space_i[1]]
                real_space_buffered = real_space.geometry.buffer(5)

                for section in assert_multipolygon(real_space.extended_geometry.difference(
                    covered_real_space_by_level[level_id].difference(real_space_buffered)
                )):
                    if not section.intersects(unwrap_geom(beacon.geometry)):
                        continue

                    area = self.get_beacon_line_of_sight(beacon, section).intersection(
                        accessible_geom_by_level[real_space_i[0]]
                    )
                    extended_line_of_sight_area = LineOfSightArea(
                        geometry=area,
                        space_ids=frozenset(
                            space_id for space_id in chain(
                                real_space.space_ids,
                                chain.from_iterable(self.real_spaces_by_level[level_id][real_space_i].space_ids
                                                    for level_id, real_space_i in real_space.extend_to)
                            ) if router.spaces[space_id].geometry_prep.intersects(area)
                        )
                    )
                    break

            if extended_line_of_sight_area is None:
                extended_line_of_sight_area = LineOfSightArea(
                    geometry=unwrap_geom(beacon.space.geometry),
                    space_ids=frozenset((beacon.space_id,)),
                )

            for peer_id in beacon_to_peer_ids[beacon.pk]:
                self.peers[peer_id].extended_line_of_sight_area = extended_line_of_sight_area

        peer_ids_80211mc = tuple(i for i, peer in enumerate(self.peers) if peer.supports80211mc)
        self.peers_with_80211mc = frozenset(peer_ids_80211mc)

        # write down frequencies based on latest data
        for m in measurements:
            for value in chain.from_iterable(reversed(m.data.wifi)):
                peer_id = self.peer_lookup.get(WifiBSSIDIdentifier(bssid=value.bssid), None)
                if peer_id is not None :
                    bssid_data = self.peers[peer_id].wifi_bssids.get(value.bssid)
                    if bssid_data and value.frequency not in bssid_data.frequencies:
                        bssid_data.frequencies.append(value.frequency)

        # count seen with
        range_peer_counter = Counter()
        for m in measurements:
            for scan in m.data.wifi:
                converted_scan = {peer_id: value for peer_id, value in self.convert_wifi_scan(scan).items()
                                  if peer_id in peer_ids_80211mc}
                if not converted_scan:
                    break

                peer_ids = sorted(converted_scan.keys())
                peer_ids_set = set(converted_scan.keys())
                range_peer_counter.update(peer_ids)
                for peer_id in peer_ids:
                    self.peers[peer_id].seen_with.update(peer_ids_set - {peer_id})
                for peer_id_0, peer_id_1 in combinations(peer_ids, 2):
                    self.peers[peer_id_0].seen_with_with[peer_id_1].update(peer_ids_set - {peer_id_0, peer_id_1})

        # find minimum peers
        minimum_peers_80211mc = set()
        remaining_well_seen: dict[int, set[int]] = {}
        for peer_id in peer_ids_80211mc:
            remaining_well_seen[peer_id] = set(self.peers[peer_id].seen_with.keys())

        while remaining_well_seen:
            best_peer_id, best_seen = max(remaining_well_seen.items(), key=lambda i: len(i[1]))
            remaining_well_seen.pop(best_peer_id, None)
            minimum_peers_80211mc.add(best_peer_id)
            for peer_id in best_seen:
                remaining_well_seen.pop(peer_id, None)
            remaining_well_seen = {
                peer_id: seen for peer_id, seen in (
                    (peer_id, seen - best_seen) for peer_id, seen in remaining_well_seen.items()
                ) if seen
            }

        self.initial_80211mc_peers = sorted(
            minimum_peers_80211mc, key=lambda peer_id: range_peer_counter[peer_id], reverse=True
        )

        for peer in self.peers:
            peer.seen_with_with = dict(peer.seen_with_with.items())

        for space in Space.objects.prefetch_related('beacon_measurements'):
            new_space = LocatorSpace.create(
                pk=space.pk,
                points=tuple(
                    LocatorPoint(
                        x=measurement.geometry.x,
                        y=measurement.geometry.y,
                        values=self.convert_scans(measurement.data, create_peers=True),
                    )
                    for measurement in space.beacon_measurements.all()
                )
            )
            if new_space.points:
                self.spaces[space.pk] = new_space

        self.space_ids = tuple(router.spaces)

        print("make beacon/space distances")
        distances = np.array(tuple(tuple(
            (
                0 if space_id == peer_space_id else (space.closest_distance(peer_point) or np.inf),
                space.furthest_distance(peer_point) or np.inf
            )
            for space_id, space in ((space_id, router.spaces[space_id]) for space_id in self.space_ids)
        ) for peer_space_id, peer_point in (
            (peer.space_id, Point(peer.xyz)) for peer in self.peers[:len(self.xyz)]
        ))) / 100
        print("distances", distances, np.max(distances))
        distances[:, :, 1] += 1
        distances[distances>255] = 255
        self.peer_space_distances = distances.astype(np.uint8)

        self.placement_helper = PointPlacementHelper()

    @staticmethod
    def get_beacon_xyz(beacon: RangingBeacon, router: Router=None) -> tuple[int, int, int]:
        return (
            int(beacon.geometry.x * 100),
            int(beacon.geometry.y * 100),
            int(((router or Router.load()).altitude_for_point(beacon.space_id, beacon.geometry)
                 + float(beacon.altitude)) * 100),
        )

    @staticmethod
    def get_beacon_identifiers(beacon: RangingBeacon) -> list[PeerIdentifier]:
        identifiers = []
        for bssid in beacon.addresses:
            identifiers.append(WifiBSSIDIdentifier(bssid=bssid.lower()))
        if beacon.ap_name:
            identifiers.append(WifiAPNameIdentifier(ap_name=beacon.ap_name))
        if beacon.ibeacon_uuid and beacon.ibeacon_major is not None and beacon.ibeacon_minor is not None:
            identifiers.append(
                IBeaconIdentifier(uuid=beacon.ibeacon_uuid, major=beacon.ibeacon_major, minor=beacon.ibeacon_minor)
            )
        return identifiers

    @staticmethod
    def get_scan_value_identifiers(scan_value: LocateWifiPeerSchema) -> Iterable[PeerIdentifier]:
        if settings.WIFI_SSIDS and scan_value.ssid not in settings.WIFI_SSIDS:
            return ()
        return (
            WifiBSSIDIdentifier(bssid=scan_value.bssid.lower()),
            *((WifiAPNameIdentifier(ap_name=scan_value.ap_name),) if scan_value.ap_name else ()),
        )

    @overload
    def get_peer_id(self, *identifiers: PeerIdentifier, create: Literal[True]) -> int:
        pass

    @overload
    def get_peer_id(self, *identifiers: PeerIdentifier) -> Optional[int]:
        pass

    def get_peer_id(self, *identifiers: PeerIdentifier, create=False):
        peer = None
        peer_id = None

        for identifier in identifiers:
            peer_id = self.peer_lookup.get(identifier, None)
            if peer_id is not None:
                peer = self.peers[peer_id]
                break
        else:
            if not create:
                return None

        if create:
            if peer_id is None:
                peer = LocatorPeer()
                peer_id = len(self.peers)
                self.peers.append(peer)
            for identifier in identifiers:
                if isinstance(identifier, WifiBSSIDIdentifier):
                    peer.wifi_bssids.setdefault(identifier, WifiBSSIDData())
                elif isinstance(identifier, WifiAPNameIdentifier):
                    if peer.ap_name and peer.ap_name != identifier.ap_name:
                        raise ValueError
                    peer.ap_name = identifier.ap_name
                elif isinstance(identifier, IBeaconIdentifier):
                    if peer.ibeacon and peer.ibeacon != identifier:
                        raise ValueError
                    peer.ibeacon = peer.ibeacon
                else:
                    raise ValueError(f"Unknown beacon identifier: {identifier!r}")
                self.peer_lookup[identifier] = peer_id

        return peer_id

    def convert_wifi_scan(self, scan_data: list[LocateWifiPeerSchema], create_peers=False) -> ScanData:
        result = {}
        for scan_value in scan_data:
            peer_ids = {
                self.get_peer_id(identifier) for identifier in self.get_scan_value_identifiers(scan_value)
            } - {None, ""}
            for peer_id in peer_ids:
                found = result.get(peer_id)
                if not found:
                    result[peer_id] = ScanDataValue(rssi=scan_value.rssi,
                                                    distance=scan_value.distance,
                                                    distance_sd=scan_value.distance_sd)
                else:
                    found.rssi = max(found.rssi, scan_value.rssi)
                    if scan_value.distance and (not found.distance or found.distance > scan_value.distance):
                        found.distance = scan_value.distance
                        found.distance_sd = scan_value.distance_sd
        return result

    def convert_ibeacon_scan(self, scan_data: list[LocateIBeaconPeerSchema], create_peers=False) -> ScanData:
        result = {}
        for scan_value in scan_data:
            peer_id = self.get_peer_id(
                IBeaconIdentifier(uuid=scan_value.uuid, major=scan_value.major, minor=scan_value.minor),
                create=create_peers
            )
            if peer_id is not None:
                result[peer_id] = ScanDataValue(ibeacon_range=scan_value.distance)
        return result

    def convert_scans(self, scans_data: BeaconMeasurementDataSchema, create_peers=False) -> ScanData:
        converted = []
        for scan in scans_data.wifi:
            converted.append(self.convert_wifi_scan(scan, create_peers=create_peers))

        for scan in scans_data.ibeacon:
            converted.append(self.convert_ibeacon_scan(scan, create_peers=create_peers))

        peer_ids = reduce(operator.or_, (frozenset(values.keys()) for values in converted), frozenset())
        return {
            peer_id: ScanDataValue.average(
                tuple(values[peer_id] for values in converted if peer_id in values)
            )
            for peer_id in peer_ids
        }

    @classmethod
    def build_filename(cls, update):
        return settings.CACHE_ROOT / MapUpdate.build_cache_key(*update) / 'locator.pickle'

    @classmethod
    def load_nocache(cls, update):
        return pickle.load(open(cls.build_filename(update), 'rb'))

    class NoUpdate:
        pass

    cached = (NoUpdate, None)

    @classmethod
    def load(cls) -> Self:
        from c3nav.mapdata.models import MapUpdate
        update = MapUpdate.last_processed_update()
        with suppress(LookupError):
            cached_update, cached_data = cls.cached
            if update == cached_update:
                return cached_data
        cached_data = cls.load_nocache(update)
        cls.cached = (update, cached_data)
        return cached_data

    def convert_raw_scan_data(self, raw_scan_data: list[LocateWifiPeerSchema]) -> ScanData:
        return self.convert_wifi_scan(raw_scan_data, create_peers=False)

    def get_xyz(self, identifier: PeerIdentifier) -> tuple[int, int, int] | None:
        i = self.get_peer_id(identifier)
        if i is None:
            return None
        return self.peers[i].xyz

    def get_all_nodes_xyz(self) -> dict[PeerIdentifier, tuple[int, int, int]]:
        return {
            next(iter(peer.wifi_bssids)): peer.xyz for peer in self.peers[:len(self.xyz)] if peer.wifi_bssids
        }

    def locate(self, raw_scan_data: list[LocateWifiPeerSchema], permissions=None,
               correct_xyz: Optional[tuple[int, int, int]] = None, stats=False, debug=settings.DEBUG) -> LocatorResult:
        # todo: support for ibeacons
        scan_data = self.convert_raw_scan_data(raw_scan_data)

        result = self.locate_range(scan_data, permissions, correct_xyz=correct_xyz, stats=stats, debug=debug)
        if result.location is not None:
            if stats:
                increment_cache_key('apistats__locatemethod__range')
            return result

        suggestions = result.suggested_peers

        if not scan_data:
            return LocatorResult(location=None, suggested_peers=suggestions)

        result = self.locate_by_beacon_positions(scan_data, permissions)
        if result is not None:
            if stats:
                increment_cache_key('apistats__locatemethod__beaconpositions')
            return LocatorResult(location=result, suggested_peers=suggestions)

        result = self.locate_rssi(scan_data, permissions)
        if result is not None:
            if stats:
                increment_cache_key('apistats__locatemethod__rssi')
        return LocatorResult(location=result, suggested_peers=suggestions)

    def locate_by_beacon_positions(self, scan_data: ScanData, permissions=None) -> Optional[CustomLocation]:
        # todo: use the line of sight things here
        scan_data_we_can_use = sorted([
            (peer_id, value) for peer_id, value in scan_data.items()
            if self.peers[peer_id].space_id and -90 < value.rssi < -10
        ], key=lambda a: -a[1].rssi)

        if not scan_data_we_can_use:
            return None

        router = Router.load()
        restrictions = router.get_restrictions(permissions)

        # get visible spaces
        best_ap_id = max(scan_data_we_can_use, key=lambda item: item[1].rssi)[0]
        space_id = self.peers[best_ap_id].space_id
        space = router.spaces[space_id]

        already_got = set()
        selected_scan_data_in_the_same_room = []
        selected_scan_data_in_other_rooms = []
        for peer_id, value in scan_data_we_can_use:
            key = tuple(self.peers[peer_id].xyz)
            if key in already_got:
                continue
            already_got.add(key)
            if self.peers[peer_id].space_id == space_id:
                selected_scan_data_in_the_same_room.append((peer_id, value))
            else:
                if not selected_scan_data_in_other_rooms:
                    selected_scan_data_in_other_rooms.append((peer_id, value))
            if (len(selected_scan_data_in_the_same_room) + len(selected_scan_data_in_other_rooms)) == 4:
                break

        selected_scan_data = selected_scan_data_in_the_same_room + selected_scan_data_in_other_rooms

        the_sum = sum((value.rssi + 90) for peer_id, value in selected_scan_data)

        level = router.levels[space.level_id]
        if not the_sum:
            point = space.point
        else:
            x = 0
            y = 0
            # sure this can be better probably
            for peer_id, value in selected_scan_data:
                x += float(self.peers[peer_id].xyz[0]) * (value.rssi+90) / the_sum
                y += float(self.peers[peer_id].xyz[1]) * (value.rssi+90) / the_sum
            point = Point(x/100, y/100)

        # todo: add some kind of jitter
        try:
            point = nearest_points(space.geometry.buffer(-0.25), point)[0]
        except KeyError:
            point = nearest_points(space.geometry.buffer(0), point)[0]

        # if we are outside a space, let's move the user into the space
        new_level, new_point = self.move_into_space(
            router=router, level=level, point=point, restrictions=restrictions,
            max_space_distance=20,
        )

        if new_point is not None:
            level = new_level
            point = new_point

        return CustomLocation(
            level=level,
            x=point.x,
            y=point.y,
            permissions=permissions,
            icon='my_location'
        )

    def locate_rssi(self, scan_data: ScanData, permissions=None) -> Optional[CustomLocation]:
        # todo: use the line of sight things here
        router = Router.load()
        restrictions = router.get_restrictions(permissions)

        # get visible spaces
        spaces = tuple(space for pk, space in self.spaces.items() if pk not in restrictions.spaces)

        # find best point
        best_peer_id = max(scan_data.items(), key=lambda v: v[1].rssi)[0]
        best_location = None
        best_score = float('inf')
        for space in spaces:
            point, score = space.get_best_point(scan_data, needed_peer_id=best_peer_id)
            if point is None:
                continue
            if score < best_score:
                location = CustomLocation(router.spaces[space.pk].level, point.x, point.y,
                                          permissions=permissions, icon='my_location')
                best_location = location
                best_score = score

        if best_location is not None:
            best_location.score = best_score

        if best_location is not None:
            return None

        return best_location

    @cached_property
    def least_squares_func(self):
        # this is effectively a lazy import to save memory… todo: do we need that?
        from scipy.optimize import minimize
        return minimize

    @cached_property
    def norm_func(self):
        # this is effectively a lazy import to save memory… todo: do we need that?
        from scipy.linalg import norm
        return norm

    def move_into_space(self, router: "Router", level: "Level", point: Point, restrictions,
                        max_space_distance: int | float = 20,
                        drop_down_through_holes=False) -> tuple["Level", "Point"]:
        new_space, new_point = self.placement_helper.get_point_and_space(
            level_id=level.pk, point=point, restrictions=restrictions,
            max_space_distance=max_space_distance,
            drop_down_through_holes=drop_down_through_holes,
        )
        if new_space is not None:
            level = router.levels[new_space.level_id]
        if level.on_top_of_id:
            level = router.levels[level.on_top_of_id]
        return level, new_point

    def _deduplicate_peer_ids(self, peer_ids: tuple[int, ...]) -> tuple[int, ...]:
        had_xyz = set()
        result = []
        for peer_id in peer_ids:
            xyz = tuple(self.xyz[peer_id, :].flatten())
            if xyz in had_xyz:
                continue
            had_xyz.add(xyz)
            result.append(peer_id)
        return tuple(result)

    def _pre_locate_range(self, scan_data: ScanData,
                          knobs: RangeLocateKnobs | None = None) -> tuple[tuple[int, ...], LocatorResult | None]:
        if knobs is None:
            knobs = RangeLocateKnobs()

        peer_ids = self._deduplicate_peer_ids(
            tuple(i for i, item in scan_data.items() if i < len(self.xyz) and item.distance and item.distance > -5)
        )

        # ignore everything with distance over 75m
        #peer_ids = tuple(peer_id for peer_id in peer_ids if scan_data[peer_id].distance < 75)

        if not peer_ids:
            return peer_ids, LocatorResult(
                location=None,
                suggested_peers=self.initial_suggested_peers
            )

        if len(peer_ids) == 1:
            return peer_ids, LocatorResult(
                location=None,
                suggested_peers=(
                        [self.peers[pid].suggestion for pid, c in self.peers[peer_ids[0]].seen_with.most_common(20)]
                        or self.initial_suggested_peers
                )
            )

        if len(peer_ids) == 2:
            # todo: maybe we can at least give something?
            return peer_ids, LocatorResult(
                location=None,
                suggested_peers=(
                        [self.peers[pid].suggestion
                         for pid, c in
                         self.peers[min(peer_ids)].seen_with_with.get(max(peer_ids), Counter()).most_common(20)]
                        or self.initial_suggested_peers
                ),
            )

        return peer_ids, None

    def check_los_overlap(self, a: LineOfSightArea, b: LineOfSightArea):
        return a.geometry_prep.intersects(b.geometry)

    def _raw_locate_range(self, peer_ids: tuple[int, ...], scan_data: ScanData,
                          debug=settings.DEBUG, knobs: RangeLocateKnobs | None = None,
                          initial_guess=None, bounds=None, restrictions=None,
                          correct_xyz: Optional[tuple[int, int, int]] = None) -> RawRangeLocatorResult | None:

        if knobs is None:
            knobs = RangeLocateKnobs()

        if len(peer_ids) == 3:
            if debug:
                print('2D trilateration')
            dimensions = 2
        else:
            if debug:
                print('3D trilateration')
            dimensions = 3

        relevant_xyz = self.xyz[peer_ids, :]



        # create 2d array with x, y, z, distance as rows

        np_ranges = np.array(tuple(float(scan_data[i].distance) for i in peer_ids)).reshape((-1, 1))*100
        np_ranges_squared = np_ranges ** 2

        mask_2d = np.tri(len(relevant_xyz), dtype=bool)
        mask_3d = np.expand_dims(mask_2d, axis=2) | np.expand_dims(mask_2d, axis=0)
        mask_2d_indices = np.tril_indices(len(relevant_xyz))
        mask_2d_xyz = np.broadcast_to(np.expand_dims(mask_2d, axis=2), mask_2d.shape+(3, ))
        mask_3d_xyz = np.broadcast_to(np.expand_dims(mask_3d, axis=3), mask_3d.shape+(3,))

        # calculating the distances and normalized vectors between beacons
        # todo: pre-calculate this

        '''
        beacon_pair_vectors = np.subtract(
            relevant_xyz.reshape((1, -1, 3)),
            relevant_xyz.reshape((-1, 1, 3)),
        ).astype(np.float64)

        beacon_pair_distances_squared = np.sum(beacon_pair_vectors ** 2, axis=2)
        beacon_pair_distances = np.sqrt(beacon_pair_distances_squared)
        beacon_pair_distances_halved = beacon_pair_distances / 2
        beacon_pair_distances_doubled = beacon_pair_distances * 2
        beacon_pair_vectors /= np.expand_dims(beacon_pair_distances, 2)

        # calculate the normalized intersection line direction vector between any triples of beacons
        # todo: pre-calculate this
        beacon_triple_vectors = np.cross(
            np.expand_dims(beacon_pair_vectors, axis=2),
            np.expand_dims(beacon_pair_vectors, axis=1),
        )
        beacon_triple_vectors /= np.expand_dims(np.linalg.norm(beacon_triple_vectors, axis=3), 3)
        beacon_triple_sideways_vectors = np.cross(
            beacon_triple_vectors, np.expand_dims(beacon_pair_vectors, 2)
        )
        beacon_triple_sideways_vectors /= np.expand_dims(np.linalg.norm(beacon_triple_sideways_vectors, axis=3), 3)
        beacon_triple_sideways_vectors_angle = np.vecdot(
            beacon_triple_sideways_vectors,
            beacon_triple_sideways_vectors.transpose((1, 2, 0, 3))
        )

        # base_point for triple intersections
        # this is the point if intersection distance from beacon 0 and from beacon 1 are zero
        intersection_start_point = relevant_xyz.reshape((1, -1, 1, 3)) - (
            beacon_triple_sideways_vectors.transpose(2, 0, 1, 3)
            * np.expand_dims(beacon_pair_distances, 2)
            / np.expand_dims(beacon_triple_sideways_vectors_angle.transpose(2, 0, 1), 3)
        )

        # get intersection points
        beacon_pair_distances_squared + np.subtract(
            np_ranges_squared.reshape((-1, 1)),
            np_ranges_squared.reshape((1, -1)),
            where=~mask_2d,
            out=None,
        )
        '''
        np_peer_ids = np.array(peer_ids)
        peer_pair_distances = self.peer_pair_distances[np.ix_(peer_ids, peer_ids)]

        # lets find out which spaces it can be and how much buffer we might need to act

        remaining_indices = np.arange(0, len(np_ranges))

        # find range pairs that are too small, drop those spheres
        # todo: maybe we can increase the radius a bit instead?
        too_small_pairs = peer_pair_distances - np_ranges.reshape((-1, 1)) - np_ranges.reshape((1, -1))
        while (too_small := too_small_pairs[np.ix_(remaining_indices, remaining_indices)] > 0).any():
            wrong_counter = Counter(chain.from_iterable(np.argwhere(too_small)))
            i = wrong_counter.most_common()[0][0]
            print("removing too small peer sphere:", relevant_xyz[remaining_indices[i]],
                  "range:", np_ranges[remaining_indices[i]])
            remaining_indices = np.delete(remaining_indices, i)

        # find ranges that are soo big they are reduntant cause they encompass another sphere
        too_big_spheres = np.any((
            (np_ranges.reshape((-1, 1)) - peer_pair_distances > np_ranges.reshape((1, -1)))
            & (np_ranges.reshape((-1, 1)) + peer_pair_distances > np_ranges.reshape((1, -1)))
        )[np.ix_(remaining_indices, remaining_indices)], axis=1)
        for i in np.argwhere(too_big_spheres).flatten():
            print("removing too big peer sphere:", relevant_xyz[remaining_indices[i]],
                  "range:", np_ranges[remaining_indices[i]])
        remaining_indices = np.delete(remaining_indices, too_big_spheres)

        if len(remaining_indices) < 3:
            # todo: well, what if we didn't discard not-so-helpful peers?
            return None

        # remove ranges that we didn't like
        np_ranges = np_ranges[remaining_indices]
        np_peer_ids = np_peer_ids[remaining_indices]
        relevant_xyz = relevant_xyz[remaining_indices]

        peer_space_distances = self.peer_space_distances[np_peer_ids, :, :]
        if restrictions and restrictions.spaces:
            space_ids = np.array(tuple(set(self.space_ids) - restrictions.spaces))
            peer_space_distances = peer_space_distances[:, space_ids, :]
        else:
            space_ids = np.array(self.space_ids)

        # unreachable_with_peers
        reachable_at_all = np.all(peer_space_distances[:, :, 0] != 255, axis=0)
        peer_space_distances = peer_space_distances[:, reachable_at_all]
        space_ids = space_ids[reachable_at_all]

        # we are subtracting the measured range from the minimum range to catch this space
        peer_spaces_in_range = (peer_space_distances[:, :, 0].astype(np.int16) - np_ranges.reshape((-1, 1))/100) <= 0

        # get spaces that are in range of all peers
        spaces_in_range = np.all(peer_spaces_in_range, axis=0)
        if not np.any(spaces_in_range):
            # okay, so the measurements don't make sense, no spaces fit
            # todo: handle this by adding some distance or updating the results
            # todo: maybe drop one peer??
            return None

        possible_spaces = space_ids[spaces_in_range]

        space_ids = space_ids[spaces_in_range]
        peer_spaces_in_range = peer_spaces_in_range[:, spaces_in_range]

        # this is about how much range would need to be added for a peer sphere to completely contain a space
        peer_spaces_diff_from_contained = peer_space_distances[:, spaces_in_range, 1] - np_ranges.reshape((-1, 1))/100
        spaces_max_diff_from_contained = np.max(peer_spaces_diff_from_contained, axis=0)
        peer_spaces_contained = (peer_spaces_diff_from_contained <= 0)

        # only use the remaining indices

        peer_bounds = relevant_xyz.reshape((1, -1, 3)) + (np.array([-1, 1]).reshape((2, 1)) * np_ranges.reshape((1, -1))).reshape((2, -1, 1))

        common_bounds = (np.array((
            np.max(peer_bounds[0], axis=0),
            np.min(peer_bounds[1], axis=0),
        )) // 100) + np.array([0, 1]).reshape((2, 1))

        peer_iter = iter(zip(relevant_xyz, np_ranges))
        peer_xyz, range = next(peer_iter)
        volume = ZConvexVolume.get_sphere(resolution=1, bounds=common_bounds, center=peer_xyz//100, radius=range/100)

        for peer_xyz, range in peer_iter:
            volume.intersect_sphere(peer_xyz//100, range/100)
            if not volume:
                break

        if not volume:
            return None

        avg = volume.get_average()
        avg = avg[:3] / avg[3]

        return RawRangeLocatorResult(
            np_peer_ids=np_peer_ids,
            np_ranges=np.hstack((relevant_xyz, np_ranges)),
            dimensions=3,
            xyz=cast(tuple[int, int, int], tuple(int(i) for i in avg*100)),
            precision=10,
            space=None,
        )

        # we're now trying to find the intersections of the spheres
        # created by the beacon positions and distances.

        # the first step is to get the pair-wise intersection circles.
        # for this, we calculate the distance of that circle's center from the first beacon
        squared_distance_from_first_beacon = beacon_pair_distances_halved + np.subtract(
            np_ranges_squared.reshape((-1, 1)),
            np_ranges_squared.reshape((1, -1)),
            where=~mask_2d,
            out=None,
        ) / beacon_pair_distances_doubled
        # todo: this is where we might filter out spheres that don't overlap
        distance_from_first_beacon = np.sqrt(squared_distance_from_first_beacon)

        # now we calculate the radius of the circle
        sideways_distance = np.sqrt(
            np.clip(np_ranges_squared.reshape((-1, 1)) - squared_distance_from_first_beacon, a_min=0, a_max=None)
        )

        '''

        # next, we get the triple-wise intersection points
        # for this, first, we treat the circles as planes and get the intersecion line
        # the intersection line between each triple will always have the same direction,
        # just be in different positions. so, we need to only determine the xyz offset.
        # luckily, the planes are only shifting in two known directions, so we can just
        # use those shifts to cheaply calculate the intersection
        beacon_triple_intersection_origin = intersection_start_point + (
            beacon_triple_sideways_vectors.transpose(2, 0, 1, 3)
            * np.expand_dims(np.expand_dims(distance_from_first_beacon, 2), 3)
            / np.expand_dims(beacon_triple_sideways_vectors_angle.transpose(2, 0, 1), 3)
        ) + (
            beacon_triple_sideways_vectors
            * np.expand_dims(np.expand_dims(distance_from_first_beacon, 0), 3)
            * np.expand_dims(beacon_triple_sideways_vectors_angle.transpose(2, 0, 1), 3)
        )

        # now we calculate the intersections between the lines and the spheres,
        # this is two dots per tripled
        dotted = np.vecdot(
            beacon_triple_vectors,
            beacon_triple_intersection_origin - relevant_xyz.reshape((-1, 1, 1, 1))
        )
        delta = (
            dotted ** 2
            - np.linalg.norm(beacon_triple_intersection_origin - relevant_xyz.reshape((-1, 1, 1, 1)), axis=3) ** 2
            - np_ranges_squared.reshape((-1, 1, 1))
        )
        if delta < -1:
            # todo: handle this
            pass # no intersections
        elif delta == 0:
            pass # one intersection
        else:
            pass # two intersections
        delta_sqrt = np.sqrt(delta)
        points = np.stack((
            beacon_triple_intersection_origin + (-dotted + delta_sqrt) * beacon_triple_vectors,
            beacon_triple_intersection_origin + (-dotted - delta_sqrt) * beacon_triple_vectors,
        ))  # two columns, then 3 dimensions for beacons, then one dimension for xyz

        # lets check which of these points are included in any of the spheres
        # if a value is negative, it means the value measured is lower than should be physically possible
        # lets add another dimension at the start column at the start, for within-sphere-checking
        # todo: decrease dtype size here somewhere
        closer_by = np_ranges.reshape((-1, 1, 1, 1, 1)) - np.linalg.norm(
            np.expand_dims(0, points) -
            relevant_xyz.reshape((-1, 1, 1, 1, 1, 1))
        )
        # todo: what if no points match?
        selected_points_mask = closer_by > -0.01
        selected_points_coords = np.argwhere(selected_points_mask)
        selected_points = points[closer_by]

        # todo: implement "Bulging out"
        minxyz = np.min(selected_points, axis=0)
        maxxyz = np.max(selected_points, axis=0)

        result = (minxyz+maxxyz) / 2
        radius = (maxxyz-minxyz) / 2

        if debug:
            #all_costs = best_two_point[:, :, :, 3]**2

            # first sum all the costs where the peers were beacon 1 or beacon 2
            #costs = np.sum(np.sum(all_costs, axis=2), axis=0)
            #costs += np.sum(np.sum(all_costs, axis=2), axis=1)
            #costs += np.sum(np.sum(all_costs, axis=1), axis=0)

            # now add all the costs where the peers were beacon 3

            #worst = np.argmax(costs)

            #print(
            #    "worst peer:", peer_ids[worst], tuple(round(i/100, 2) for i in relevant_xyz[worst]),
            #)

            ijk = np.unravel_index(np.argmin(best_two_point[:, :, :, 3]), shape=best_two_point.shape[:3])
            best = best_two_point[ijk]
            print(
                "best three peers:", tuple(relevant_xyz[i] for i in ijk),
                f"off by {best[3]/100:.2f}m,",
                f"pos: {tuple(round(i/100, 2) for i in best[:3])},",
                ("" if correct_xyz is None else f"off by correct: {np.linalg.norm(best[:3]-correct_xyz)/100:.1f}m"),
            )

        """
        # determine distance between all pairs of beacons featured in this scan
        # todo: this features every pair twice, of course, would be nice to avoid
        actual_beacon_pair_distances = np.linalg.norm(
            np.repeat(relevant_xyz.reshape((-1, 1, 3)), repeats=len(peer_ids), axis=1)
            - np.repeat(relevant_xyz.reshape((1, -1, 3)), repeats=len(peer_ids), axis=0),
            axis=2,
        )

        # get sum of distance between all pairs of beacons featured in this scan
        # todo: this features every pair twice, of course, would be nice to avoid
        range_pairs_summed = (
            np.repeat(np_ranges[:, 3].reshape((-1, 1)), repeats=len(peer_ids), axis=1)
            + np.repeat(np_ranges[:, 3].reshape((1, -1)), repeats=len(peer_ids), axis=0),
        )
        """

        # lets see how far off any of these are
        # every positive value here means that in order for this measurement to be physically possible,
        # these two access points would have to be closer together. this is unlikely.
        # todo: add allowance for user moving?

        debug = False

        #print(np_ranges)

        measured_ranges = np.clip(np_ranges[:, 3], a_min=0, a_max=None)
        #print('a', measured_ranges)
        # measured_ranges[measured_ranges<1] = 1
        #print('b', measured_ranges)

        if debug:
            print("relevant", relevant_xyz)
            print("measured_ranges", measured_ranges)

        rssis = np.array(tuple(scan_data[i].rssi for i in peer_ids))
        inaccurate_bonus = np.array([scan_data[i].distance_sd == 0.15 for i in peer_ids])

        factors = np.ones(rssis.shape)

        # over 75m measurements are less accurate – this factor is better than 0.5 … but now we do this better :)
        factors[measured_ranges < knobs.factor0start*100] = knobs.factor0
        factors[measured_ranges > knobs.factor1start*100] = knobs.factor1
        factors[measured_ranges > knobs.factor2start*100] = knobs.factor2

        router = Router.load()

        # select the space – this is currently our main optimization: todo: make this more performant?
        strongest_measurements = sorted(scan_data.items(), key=lambda a: a[1].rssi, reverse=True)

        must_be_in_area = None
        close_to_area = None

        # collect line of sight areas of APs with reception so strong we expect them to have line of sight
        los_rssi = max(-50, strongest_measurements[0][1].rssi-5)
        los_peers = [
            self.peers[peer_id] for peer_id, measurement in strongest_measurements[:3]
            if measurement.rssi > los_rssi
        ]
        possible_extended_los_peers = [self.peers[peer_id] for peer_id, measurement in strongest_measurements]
        if los_peers:
            main_los_peer = 0
            if len(los_peers) == 3:
                if self.check_los_overlap(los_peers[0].line_of_sight_area, los_peers[1].line_of_sight_area):
                    if self.check_los_overlap(los_peers[0].line_of_sight_area, los_peers[2].line_of_sight_area):
                        main_los_peer = 0
                    elif self.check_los_overlap(los_peers[1].line_of_sight_area, los_peers[2].line_of_sight_area):
                        main_los_peer = 1
                elif self.check_los_overlap(los_peers[1].line_of_sight_area, los_peers[2].line_of_sight_area):
                    if self.check_los_overlap(los_peers[2].line_of_sight_area, los_peers[0].line_of_sight_area):
                        main_los_peer = 2
            else:
                main_los_peer = 0
            must_be_in_area = los_peers[main_los_peer].line_of_sight_area
            possible_extended_los_peers = (
                  possible_extended_los_peers[:main_los_peer]+possible_extended_los_peers[main_los_peer+1:]
            )

        if must_be_in_area is None:
            print("must be in area is None")
            if self.check_los_overlap(possible_extended_los_peers[0].line_of_sight_area,
                                        possible_extended_los_peers[1].extended_line_of_sight_area):
                must_be_in_area = possible_extended_los_peers[0].extended_line_of_sight_area
            else:
                must_be_in_area = possible_extended_los_peers[0].extended_line_of_sight_area
            close_to_area = possible_extended_los_peers[1].extended_line_of_sight_area
        else:
            close_to_area = possible_extended_los_peers[0].extended_line_of_sight_area

        minx, miny, maxx, maxy = (int(i * 100) for i in must_be_in_area.geometry.bounds)

        # rating the guess by calculating the distances
        # negative if the measured distance is higher than it should be for this guess
        def add_to_guess(guess):
            if len(guess) > 2:
                return guess
            point = Point(*guess)
            if len(must_be_in_area.space_ids) == 1:
                space = router.spaces[next(iter(must_be_in_area.space_ids))]
            else:
                spaces = [router.spaces[space_id] for space_id in must_be_in_area.space_ids]
                try:
                    space = next(iter(space for space in spaces if space.geometry_prep.intersects(point)))
                except StopIteration:
                    space = min(spaces, key=lambda a: a.geometry.distance(point))
            return np.array(
                (*guess, int(space.altitudearea_for_point(point).get_altitude(point)*100))
            )

        def diff_func(guess):
            result = self.norm_func(np_ranges[:, :3] - guess, axis=1)
            # print(result)
            return result
            # factors = self.norm_func(np_ranges[:, :dimensions] - guess[:dimensions], axis=1) / measured_ranges
            # return factors - np.mean(factors)

        def cost_func(guess):
            if debug:
                print("guess", guess)

            guess_distances = diff_func(add_to_guess(guess))
            inaccuracy_cm = measured_ranges - guess_distances  # negative if it's measured closer than should be possible
            inaccuracy = inaccuracy_cm
            #inaccuracy = (measured_ranges / guess_distances) - 1

            if debug:
                print("diff", inaccuracy)


            #max_inaccuracy = np.argmax(inaccuracy)

            # before we do the next step, we should make sure the worst value might be filtered out

            # for access points more than 10m (=1000cm) away, we don't allow the offset to be below -2m (=-200cm)
            # but, somehow, this works better if the threshold is at +200cm. why?
            # this is one of the most important optimizations
            too_far_select = (
                (inaccuracy_cm < knobs.too_far_inaccuracy0)
                | ((guess_distances > knobs.too_far_threshold) & (inaccuracy_cm < knobs.too_far_inaccuracy1))
            )
            if debug:
                print("too_far_select", too_far_select)
            inaccuracy[(inaccuracy_cm < 0)] *= knobs.too_far_penalty

            # time to factor bad measurements less – this also helps quite a bit
            inaccuracy *= factors

            #this_bonus = ~too_far_select & inaccurate_bonus
            #inaccuracy[this_bonus] /= 8

            if debug:
                print("corrected offset", inaccuracy)

            cost = np.sum((inaccuracy ** 2))

            point = Point(*guess[:2]/100)
            if not must_be_in_area.geometry_prep.intersects(point):
                cost += (must_be_in_area.geometry.distance(point) * knobs.must_be_in_penalty)**2
            if not close_to_area.geometry_prep.intersects(point):
                cost += (close_to_area.geometry.distance(point) * knobs.close_to_penalty)**2

            if debug:
                print("cost", inaccuracy, cost)
            return cost

        minzs, maxzs = zip(*(router.spaces[space_id].minz_maxz for space_id in must_be_in_area.space_ids))
        if dimensions == 3:
            minzs = [z for z in minzs if z is not None]
            maxzs = [z for z in maxzs if z is not None]
            if not minzs:
                raise ValueError
            minz, maxz = min(minzs), max(maxzs)
        else:
            allzs = set((*minzs, *maxzs))
            if len(allzs) == 1:
                minz = maxz = next(iter(allzs))
            else:
                minz = maxz = None

        bounds = ((minx, maxx), (miny, maxy))
        initial_guess = tuple(int(i * 100) for i in must_be_in_area.start_points[0].coords[0])
        if minz is not None:
            bounds += ((minz, maxz), )
            initial_guess += ((minz+maxz)/2, )

        #bounds = tuple(zip(min_xyz[:2], max_xyz[:2]))

        #if dimensions == 3:
        #    bounds += ((min(relevant_xyz[:, 2]), max(relevant_xyz[:, 2])),)

        if False:
            results = self.least_squares_func(
                fun=cost_func,
                # jac="3-point",
                #loss="linear",
                bounds=bounds,
                #x_scale=10,
                x0=initial_guess,
                tol=1,
            )
        elif False:
            results = self.least_squares_func(
                fun=cost_func,
                # jac="3-point",
                # loss="linear",
                bounds=bounds,
                # x_scale=10,
                x0=initial_guess,
                tol=1,
            )

            bounds = (
                (max(results.x[0]-2000, bounds[0][0]), min(results.x[0]+2000, bounds[0][1])),
                (max(results.x[1]-2000, bounds[1][0]), min(results.x[1]+2000, bounds[1][1])),
                *(
                    ((max(results.x[2]-1000, bounds[2][0]), min(results.x[2] + 1000, bounds[2][1])),)
                    if len(bounds) > 2 else ()
                )
            )

            from scipy.optimize import basinhopping
            def accept_test(f_new, x_new, f_old, x_old):
                return must_be_in_area.geometry_prep.intersects(Point(*x_new[:2] / 100))

            results = basinhopping(
                func=cost_func,
                minimizer_kwargs=dict(
                    bounds=bounds,
                    tol=0.1,
                ),
                accept_test=accept_test,
                x0=results.x,
                niter=10,  # todo: good idea to try out stuff here… higher can be a bit nicer
                #stepsize=10,  # todo: good idea to try out stuff here
                #stepwise_factor=0.9,
            )

        elif True:
            # this is currently by far the best one
            from scipy.optimize import basinhopping
            def accept_test(f_new, x_new, f_old, x_old):
                return must_be_in_area.geometry_prep.intersects(Point(*x_new[:2] / 100))

            results = basinhopping(
                func=cost_func,
                minimizer_kwargs=dict(
                    bounds=bounds,
                    tol=2,
                ),
                rng=1,
                accept_test=accept_test,
                x0=initial_guess,
                niter=5,  # todo: good idea to try out stuff here… higher can be a bit nicer
                stepsize=knobs.stepsize,  # todo: good idea to try out stuff here
                stepwise_factor=knobs.stepwise_factor,
                target_accept_rate=knobs.target_accept_rate,
            )

            bounds = (
                (max(results.x[0] - 1000, bounds[0][0]), min(results.x[0] + 1000, bounds[0][1])),
                (max(results.x[1] - 1000, bounds[1][0]), min(results.x[1] + 1000, bounds[1][1])),
                *(
                    ((max(results.x[2] - 1000, bounds[2][0]), min(results.x[2] + 1000, bounds[2][1])),)
                    if len(bounds) > 2 else ()
                )
            )

            results = self.least_squares_func(
                fun=cost_func,
                # jac="3-point",
                # loss="linear",
                bounds=bounds,
                # x_scale=10,
                x0=results.x,
                tol=0.1,
            )

        else:
            # best results currently, but pretty slow
            from scipy.optimize import differential_evolution
            results = differential_evolution(
                func=cost_func,
                bounds=bounds,
                x0=initial_guess,
                tol=0.5,
                rng=1,
                polish=False,
            )

            bounds = (
                (max(results.x[0] - 200, bounds[0][0]), min(results.x[0] + 200, bounds[0][1])),
                (max(results.x[1] - 200, bounds[1][0]), min(results.x[1] + 200, bounds[1][1])),
                *(
                    ((max(results.x[2] - 200, bounds[2][0]), min(results.x[2] + 200, bounds[2][1])),)
                    if len(bounds) > 2 else ()
                )
            )

            result = self.least_squares_func(
                fun=cost_func,
                # jac="3-point",
                # loss="linear",
                bounds=bounds,
                # x_scale=10,
                x0=results.x,
                tol=0.1,
            )



        result_x = tuple(add_to_guess(results.x))

        # move point into line of sight area if needed
        point = Point(*(i/100 for i in result_x[:2]))
        if not must_be_in_area.geometry_prep.intersects(point):
            # todo: this buffer operation could be somewhere else to be faster
            point = nearest_points(must_be_in_area.geometry.buffer(-0.05), Point(point))[0]
            result_x = (int(point.x*100), int(point.y*100), result_x[2])

        # determine space
        if len(must_be_in_area.space_ids) == 1:
            located_space = router.spaces[next(iter(must_be_in_area.space_ids))]
        else:
            spaces = [router.spaces[space_id] for space_id in must_be_in_area.space_ids]
            for space in spaces:
                if space.geometry_prep.intersects(point):
                    located_space = space
                    break
            else:
                #print("this. shouldnt. happen.")

                #fig, ax = plt.subplots()
                #for polygon in assert_multipolygon(must_be_in_area.geometry):
                #    plot_polygon(polygon, ax=ax, facecolor=(0, 0, 0, 0.1), add_points=False, linewidth=0)
                #
                #for space_id in must_be_in_area.space_ids:
                #    for polygon in assert_multipolygon(router.spaces[space_id].geometry):
                #        plot_polygon(polygon, ax=ax, facecolor=(0, 0, 1, 0.1), add_points=False, linewidth=0)

                #ax.scatter(x=[point.x], y=[point.y], c="red", s=30)
                #plt.show()
                located_space = min(spaces, key=lambda a: a.geometry.distance(point))

        precision = round(float(np.std(diff_func(result_x) - measured_ranges)) / 100, 2)

        return RawRangeLocatorResult(
            np_ranges=np_ranges,
            dimensions=cast(Literal[2, 3], dimensions),
            xyz=cast(tuple[int, int, int], result_x),
            precision=precision,
            space=located_space,
        )
        '''

    def raw_locate_range(self, scan_data: ScanData, debug=settings.DEBUG,
                         knobs: RangeLocateKnobs | None = None,
                         initial_guess=None, bounds=None) -> RawRangeLocatorResult | None:
        if knobs is None:
            knobs = RangeLocateKnobs()
        peer_ids, result = self._pre_locate_range(scan_data, knobs=knobs)
        if result is not None:
            return None

        return self._raw_locate_range(peer_ids, scan_data, debug, knobs=knobs,
                                      initial_guess=initial_guess, bounds=bounds)


    def locate_range(self, scan_data: ScanData, permissions=None, orig_addr=None,
                     correct_xyz: Optional[tuple[int, int, int]] = None, stats=False,
                     debug=settings.DEBUG) -> LocatorResult:
        peer_ids, result = self._pre_locate_range(scan_data)
        if result is not None:
            return result

        router = Router.load()
        restrictions = router.get_restrictions(permissions)

        result: RawRangeLocatorResult | None = self._raw_locate_range(
            peer_ids, scan_data, restrictions=restrictions,
            correct_xyz=correct_xyz, debug=debug
        )
        if result is None:
            # todo: suggest peers!
            return LocatorResult(
                location=None,
                suggested_peers=[],
            )

        result_pos = tuple(i/100 for i in result.xyz)

        result_distances = self.norm_func(result.np_ranges[:, :result.dimensions]
                                          - result.xyz[:result.dimensions], axis=1)/100

        point = Point(result_pos[0], result_pos[1])

        if result.space is None or result.space.id in restrictions.spaces:
            level = router.levels[router.level_id_for_xyz(
                # -1.3m cause we assume people to be above ground
                (result_pos[0], result_pos[1], result_pos[2] - (1.3 if result.dimensions == 3 else 0)),
                restrictions=None, # yeah this is right
            )]
        else:
            level = router.levels[result.space.level_id]

        if level.on_top_of_id:
            level = router.levels[level.on_top_of_id]

        # analyse
        analysis = []
        if correct_xyz is not None:
            distance = float(np.linalg.norm(result.xyz[:result.dimensions] - np.array(correct_xyz[:result.dimensions])))/100
            distance_2d = float(np.linalg.norm(result.xyz[:2] - np.array(correct_xyz[:2]))) / 100

            analysis.append(
                f"{tuple(round(float(i)/100, 2) for i in correct_xyz)} → "
                f"({result.dimensions}D) {tuple(round(float(i)/100, 2) for i in result.xyz)}"
                f"(off by {distance:.2f} m" + (f" (2D: {distance_2d:.2f} m" if result.dimensions > 2 else "") + ")"
            )
            correct_distances = np.linalg.norm(self.xyz[result.np_peer_ids, :] - np.array(correct_xyz), axis=1) / 100
        else:
            correct_distances = (None,) * len(result.np_peer_ids)

        for peer_id, result_distance, correct_distance in zip(result.np_peer_ids, result_distances, correct_distances):
            peer = self.peers[peer_id]
            value = scan_data[peer_id]
            analysis.append(f"{tuple(round(float(i)/100, 2) for i in peer.xyz)}: "
                            f"{value.distance:.2f} m (sd: {value.distance_sd:.2f} m) - {value.rssi} dB")
            analysis.append(f" → result: {round(float(result_distance), 2):.2f} m"
                            f" ({value.distance-result_distance:+.1f} m)" +
                            (f" → correct: {correct_distance:.2f} m"
                             f" ({value.distance-correct_distance:+.1f} m)"
                             f" → {correct_distance-result_distance:+.1f} m" if correct_distance is not None else ""))

        # if we are outside a space, let's move the user into the space
        if result.space is None or result.space.id in restrictions.spaces:
            new_level, new_point = self.move_into_space(
                router=router, level=level, point=point,
                restrictions=restrictions, max_space_distance=20,
            )
        else:
            new_level, new_point = None, None

        if new_point is not None:
            level = new_level
            point = new_point

            # point may have been moved so we need to update the precision too
            result.precision = round(result.precision + np.linalg.norm((new_point.x-point.x, new_point.y-point.y)), 2)

        # create location
        location = CustomLocation(
            level=level,
            x=point.x,
            y=point.y,
            permissions=permissions,
            icon='my_location'
        )
        location.z = result_pos[2]

        # get suggested peers
        remaining_peer_ids = tuple(self.peers_with_80211mc - set(peer_ids))
        #print(remaining_peer_ids, self.xyz)
        distances = (
            np.linalg.norm(self.xyz[remaining_peer_ids, :] - np.array(tuple(int(i)*100 for i in result_pos)), axis=1)
        )
        suggested_ids = sorted(list(zip(remaining_peer_ids, distances)), key=itemgetter(1))
        index = bisect.bisect_left([dist for i, dist in suggested_ids], 50)
        suggestions = [
            self.peers[peer_id].suggestion
            for peer_id, distance in (suggested_ids[:10] if index < 10 else suggested_ids[:index])
        ]

        orig_xyz = None
        if debug:
            print('orig_addr', orig_addr)
            if orig_addr:
                orig_xyz = self.get_xyz(orig_addr)
                if orig_xyz:
                    orig_xyz = np.array(orig_xyz)

            print()
            print("result:", ", ".join(("%.2f" % i) for i in tuple(result_pos)))
            if orig_xyz is not None:
                print("correct:", ", ".join(("%.2f" % i) for i in tuple(orig_xyz)))
                print("diff:", ", ".join(("%.2f" % i) for i in tuple(orig_xyz-result_pos)))
            print()
            print("measured ranges:", ", ".join(("%.2f" % i) for i in tuple(result.np_ranges[:, 3])))
            print("result ranges:", ", ".join(
                ("%.2f" % i) for i in tuple(self.norm_func(result.np_ranges[:, :result.dimensions] - result_pos[:result.dimensions], axis=1))
            ))
            if orig_xyz is not None:
                print("correct ranges:", ", ".join(
                    ("%.2f" % i)
                    for i in tuple(self.norm_func(result.np_ranges[:, :result.dimensions] - orig_xyz[:result.dimensions], axis=1))
                ))
            print()
            #print("diff result-measured:", ", ".join(
            #    ("%.2f" % i) for i in
            #    tuple(diff_func(result_pos))
            #))
            #if orig_xyz is not None:
            #    print("diff correct-measured:", ", ".join(
            #        ("%.2f" % i) for i in
            #        tuple(diff_func(orig_xyz))
             #   ))

            #def print_cost(title, pos):
            #    cost = cost_func(pos)
            #    print(title, ", ".join(
            #        ("%.2f" % i) for i in cost
            #    ), '=', np.sum(cost**2))
            #print_cost("cost:", result_pos)
            #if orig_xyz is not None:
            #    print_cost("cost of correct position:", orig_xyz)
            if result.dimensions > 2:
                print("height:", result_pos[2])
            # print("scale:", (factor or results.x[3]))

        if stats:
            increment_cache_key('apistats__locaterangepeers__%s' % len(peer_ids))

        return LocatorResult(
            location=location,
            suggested_peers=suggestions,
            analysis=analysis,
            precision=result.precision,
        )


no_signal = int(-90)**2


@dataclass
class LocatorSpace:
    pk: int
    points: list[LocatorPoint]
    peer_ids: frozenset[int]
    peer_lookup: dict[int, int]
    levels: np.array

    @classmethod
    def create(cls, pk: int, points: Sequence[LocatorPoint]):
        peer_set = reduce(operator.or_, (frozenset(point.values.keys()) for point in points), frozenset())
        peers = tuple(peer_set)
        peer_lookup = {peer_id: i for i, peer_id in enumerate(peers)}
        levels = np.full((len(points), len(peers)), fill_value=no_signal, dtype=np.int64)
        for i, point in enumerate(points):
            for peer_id, value in point.values.items():
                if value.rssi is None:
                    continue  # todo: ibeaconrange
                levels[i][peer_lookup[peer_id]] = int(value.rssi)**2

        return cls(
            pk=pk,
            points=list(points),
            peer_ids=peer_set,
            peer_lookup=peer_lookup,
            levels=levels,
        )

    def get_best_point(self, scan_values: ScanData,
                       needed_peer_id=None) -> tuple[LocatorPoint, float] | tuple[None, None]:
        # check if this space knows the needed peer id, otherwise no results here
        if needed_peer_id not in self.peer_ids:
            return None, None

        # peers that this space knows
        peer_ids = frozenset(scan_values.keys()) & self.peer_ids
        penalty = 0
        for peer_id, value in scan_values.items():
            if peer_id not in self.peer_ids:
                penalty += (value.rssi - no_signal)**2

        peers = tuple(self.peer_lookup[peer_id] for peer_id in peer_ids)
        values = np.array(tuple(scan_values[peer_id].rssi for peer_id in peer_ids), dtype=np.int64)

        # acceptable points need to have a value for the needed_peer_id
        points = tuple(
            np.argwhere(self.levels[:, self.peer_lookup[needed_peer_id]] > 0).ravel()
        )
        if not points:
            return None, None

        scores = (np.sum(
            (self.levels[np.array(points, dtype=np.uint32).reshape((-1, 1)), peers] - values)**2,
            axis=1
        )+penalty) / len(scan_values)
        best_point_i = np.argmin(scores).ravel()[0]
        best_point = points[best_point_i]
        return self.points[best_point], scores[best_point_i]
