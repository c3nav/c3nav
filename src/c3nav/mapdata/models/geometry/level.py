from collections import namedtuple
from decimal import Decimal
from typing import Sequence, NamedTuple

import numpy as np
from django.core.exceptions import ObjectDoesNotExist
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import CheckConstraint, Q
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django_pydantic_field import SchemaField
from scipy.interpolate._rbfinterp import RBFInterpolator
from shapely.geometry import MultiPolygon

from c3nav.mapdata.fields import GeometryField, I18nField
from c3nav.mapdata.grid import grid
from c3nav.mapdata.models import Level
from c3nav.mapdata.models.access import AccessRestrictionMixin
from c3nav.mapdata.models.geometry.base import GeometryMixin
from c3nav.mapdata.models.locations import SpecificLocation, LoadGroup
from c3nav.mapdata.utils.cache.changes import changed_geometries


class LevelGeometryMixin(GeometryMixin):
    level = models.ForeignKey('mapdata.Level', on_delete=models.CASCADE, verbose_name=_('level'))

    class Meta:
        abstract = True

    def get_geojson_properties(self, *args, **kwargs) -> dict:
        result = super().get_geojson_properties(*args, **kwargs)
        result['level'] = self.level_id
        if hasattr(self, 'get_color'):
            from c3nav.mapdata.render.theme import ColorManager
            color = self.get_color(ColorManager.for_theme(None))
            if color:
                result['color'] = color
        if hasattr(self, 'opacity'):
            result['opacity'] = self.opacity
        return result

    def details_display(self, **kwargs):
        result = super().details_display(**kwargs)
        result['display'].insert(3, (
            _('Level'),
            {
                'id': self.level_id,
                'slug': self.level.effective_slug,
                'title': self.level.title,
                'can_search': self.level.can_search,
            },
        ))
        result['level'] = self.level_id
        return result

    @property
    def subtitle(self):
        base_subtitle = super().subtitle
        level = getattr(self, '_level_cache', None)
        if level is not None:
            return format_lazy(_('{category}, {level}'),
                               category=base_subtitle,
                               level=level.title)
        return base_subtitle

    def register_change(self, force=False):
        all_geometry_changed = force or self._state.adding or self.all_geometry_changed
        if all_geometry_changed or self.geometry_changed:
            changed_geometries.register(
                self.level_id, self.geometry if force or all_geometry_changed else self.get_changed_geometry()
            )

    def register_delete(self):
        changed_geometries.register(self.level_id, self.geometry)

    @classmethod
    def q_for_request(cls, request, prefix='', allow_none=False):
        return (
            super().q_for_request(request, prefix=prefix, allow_none=allow_none) &
            Level.q_for_request(request, prefix=prefix+'level__', allow_none=allow_none)
        )

    def pre_save_changed_geometries(self):
        self.register_change()

    @cached_property
    def main_level_id(self):
        try:
            return self.level.on_top_of_id or self.level_id
        except ObjectDoesNotExist:
            return None

    def save(self, *args, **kwargs):
        self.pre_save_changed_geometries()
        super().save(*args, **kwargs)


class Building(LevelGeometryMixin, models.Model):
    """
    The outline of a building on a specific level
    """
    geometry = GeometryField('polygon')

    class Meta:
        verbose_name = _('Building')
        verbose_name_plural = _('Buildings')
        default_related_name = 'buildings'


class Space(LevelGeometryMixin, SpecificLocation, models.Model):
    """
    An accessible space. Shouldn't overlap with spaces on the same level.
    """
    geometry = GeometryField('polygon')
    height = models.DecimalField(_('height'), max_digits=6, decimal_places=2, null=True, blank=True,
                                 validators=[MinValueValidator(Decimal('0'))])
    outside = models.BooleanField(default=False, verbose_name=_('only outside of building'))
    enter_description = I18nField(_('Enter description'), blank=True, fallback_language=None)
    base_mapdata_accessible = models.BooleanField(default=False,
                                                  verbose_name=_('always accessible (overwrites base mapdata setting)'))

    load_group_contribute = models.ForeignKey(LoadGroup, on_delete=models.SET_NULL, null=True, blank=True,
                                              verbose_name=_('contribute to load group'))

    identifyable = models.BooleanField(null=True, default=None,
                                       verbose_name=_('easily identifyable/findable'),
                                       help_text=_('if unknown, this will be a quest. if yes, quests for enter, '
                                                   'leave or cross descriptions to this room will be generated.'))
    media_panel_done = models.BooleanField(default=False, verbose_name=_("All media panels mapped"))

    internal_room_number = models.CharField(null=True, blank=True, verbose_name=_("Internal Room Number"))

    class Meta:
        verbose_name = _('Space')
        verbose_name_plural = _('Spaces')
        default_related_name = 'spaces'

    @property
    def grid_square(self):
        if "geometry" in self.get_deferred_fields():
            return None
        return grid.get_squares_for_bounds(self.geometry.bounds) or ''

    @property
    def subtitle(self):
        base_subtitle = super().subtitle
        if self.internal_room_number and self.internal_room_number != '-':
            return format_lazy(_('{internal_room_number}, {rest}'),
                               internal_room_number=self.internal_room_number,
                               rest=base_subtitle)
        return base_subtitle

    def details_display(self, editor_url=True, **kwargs):
        result = super().details_display(**kwargs)
        result['display'].extend([
            (_('height'), self.height),
            (_('outside only'), _('Yes') if self.outside else _('No')),
        ])
        if editor_url:
            result['editor_url'] = reverse('editor.spaces.detail', kwargs={'level': self.level_id, 'pk': self.pk})
        return result


class Door(LevelGeometryMixin, AccessRestrictionMixin, models.Model):
    """
    A connection between two spaces
    """
    geometry = GeometryField('polygon')
    name = models.CharField(_('Name'), unique=True, max_length=50, blank=True, null=True)
    todo = models.BooleanField(default=False, verbose_name=_('todo'))

    class Meta:
        verbose_name = _('Door')
        verbose_name_plural = _('Doors')
        default_related_name = 'doors'

    def get_geojson_properties(self, *args, **kwargs) -> dict:
        result = super().get_geojson_properties(*args, **kwargs)
        if self.todo:
            result['color'] = "#FFFF00"
        return result

    @property
    def title(self):
        return ('*TODO* ' if self.todo else '') + (self.name or super().title)


class ItemWithValue:
    def __init__(self, obj, func):
        self.obj = obj
        self._func = func

    @cached_property
    def value(self):
        return self._func()


class AltitudeAreaPoint(NamedTuple):
    coordinates: tuple[float, float]
    altitude: float


RampConnectedTo = namedtuple('RampConnectedTo', ('area', 'intersections'))


class AltitudeArea(LevelGeometryMixin, models.Model):
    """
    An altitude area
    """
    geometry: MultiPolygon = GeometryField('multipolygon')
    altitude = models.DecimalField(_('altitude'), null=True, max_digits=6, decimal_places=2)
    points: Sequence[AltitudeAreaPoint] = SchemaField(schema=list[AltitudeAreaPoint], null=True)

    constraints = (
        CheckConstraint(condition=(Q(points__isnull=True, altitude__isnull=False) |
                                   Q(points__isnull=False, altitude__isnull=True)),
                        name="altitudearea_needs_precisely_one_of_altitude_or_points"),
    )

    class Meta:
        verbose_name = _('Altitude Area')
        verbose_name_plural = _('Altitude Areas')
        default_related_name = 'altitudeareas'
        ordering = ('altitude', )

    def __str__(self):
        return f'<Altitudearea #{self.pk} // Level #{self.level_id}, Bounds: {self.geometry.bounds}>'

    def get_altitudes(self, points):
        points = np.asanyarray(points).reshape((-1, 2))
        if self.altitude is not None:
            return np.full((points.shape[0],), fill_value=float(self.altitude))

        if len(self.points) == 1:
            raise ValueError

        max_altitude = max(p.altitude for p in self.points)
        min_altitude = min(p.altitude for p in self.points)

        if len(self.points) == 2:
            slope = np.array(self.points[1].coordinates) - np.array(self.points[0].coordinates)
            distances = (
                (np.sum(((points - np.array(self.points[0].coordinates)) * slope), axis=1)
                / (slope ** 2).sum()).clip(0, 1)
            )
            altitudes = self.points[0].altitude + distances*(self.points[1].altitude-self.points[0].altitude)
        else:
            altitudes = RBFInterpolator(
                np.array([p.coordinates for p in self.points]),
                np.array([p.altitude for p in self.points])
            )(points)

        return np.clip(altitudes, a_min=min_altitude, a_max=max_altitude)

    @classmethod
    def recalculate(cls):
        from c3nav.mapdata.altitudeareabuilder import AltitudeAreaBuilder
        AltitudeAreaBuilder.build()