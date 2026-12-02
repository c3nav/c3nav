import mimetypes
import typing
from contextlib import suppress

from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.cache import cache
from django.core.exceptions import FieldDoesNotExist, PermissionDenied
from django.db import IntegrityError, models
from django.db.models import Q
from django.forms.formsets import formset_factory
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from c3nav.editor import overlay
from django.views.decorators.http import etag
from shapely import LineString

from c3nav.editor.forms import GraphEdgeSettingsForm, GraphEditorActionForm, get_editor_form, DoorGraphForm, \
    SelectLevelForm, SelectSpaceForm, ConfirmDeleteForm, get_editor_geometry_form
from c3nav.editor.utils import DefaultEditUtils, LevelChildEditUtils, SpaceChildEditUtils
from c3nav.editor.views.base import editor_etag_func, sidebar_view, accesses_mapdata
from c3nav.mapdata.models import Level, Space, LocationGroupCategory, GraphNode, GraphEdge, Door, Stair
from c3nav.mapdata.models.access import AccessPermission, AccessRestriction, AccessRestrictionGroup
from c3nav.mapdata.utils.geometry import unwrap_geom
from c3nav.mapdata.utils.user import can_access_editor


def child_model(request, model: typing.Union[str, models.Model], kwargs=None, parent=None):
    if isinstance(model, str):
        model = apps.get_model(app_label="mapdata", model_name=model)
    related_name = model._meta.default_related_name
    if parent is not None:
        qs = getattr(parent, related_name)
        if hasattr(model, 'q_for_request'):
            qs = qs.filter(model.q_for_request(request))
        count = qs.count()
    else:
        count = None
    return {
        'title': model._meta.verbose_name_plural,
        'url': reverse('editor.'+related_name+'.list', kwargs=kwargs),
        'count': count,
    }


@etag(editor_etag_func)
@accesses_mapdata
@sidebar_view
def main_index(request):
    return render(request, 'editor/index.html', {
        'levels': Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True),
        'can_create_level': (request.user_permissions.can_access_base_mapdata and
                             request.changeset.can_edit(request)),
        'child_models': [
            child_model(request, 'LocationGroupCategory'),
            child_model(request, 'LocationGroup'),
            child_model(request, 'ObstacleGroup'),
            child_model(request, 'GroundAltitude'),
            child_model(request, 'DynamicLocation'),
            child_model(request, 'WayType'),
            child_model(request, 'AccessRestriction'),
            child_model(request, 'AccessRestrictionGroup'),
            child_model(request, 'LabelSettings'),
            child_model(request, 'LoadGroup'),
            child_model(request, 'Source'),
            child_model(request, 'Theme'),
            child_model(request, 'DataOverlay'),
        ],
    })


@etag(editor_etag_func)
@accesses_mapdata
@sidebar_view
def level_detail(request, pk):
    qs = Level.objects.filter(Level.q_for_request(request))
    level = get_object_or_404(qs.select_related('on_top_of').prefetch_related('levels_on_top'), pk=pk)

    if request.user_permissions.can_access_base_mapdata:
        submodels = ('Building', 'Space', 'Door')
    else:
        submodels = ('Space', )

    return render(request, 'editor/level.html', {
        'levels': Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True),
        'level': level,
        'level_url': 'editor.levels.detail',
        'level_as_pk': True,
        'can_edit_graph': request.user_permissions.can_access_base_mapdata,
        'can_create_level': (request.user_permissions.can_access_base_mapdata and
                             request.changeset.can_edit(request)),

        'child_models': [child_model(request, model_name, kwargs={'level': pk}, parent=level)
                         for model_name in submodels],
        'levels_on_top': level.levels_on_top.filter(Level.q_for_request(request)).all(),
        'geometry_url': ('/api/v2/editor/geometries/level/'+str(level.primary_level_pk)
                         if request.user_permissions.can_access_base_mapdata else None),
    })


@etag(editor_etag_func)
@accesses_mapdata
@sidebar_view
def space_detail(request, level, pk):
    # todo: HOW TO GET DATA
    qs = Space.objects.filter(Space.q_for_request(request))
    space = get_object_or_404(qs.select_related('level'), level__pk=level, pk=pk)

    edit_utils = SpaceChildEditUtils(space, request)

    if edit_utils.can_access_child_base_mapdata:
        submodels = ('POI', 'Area', 'Obstacle', 'LineObstacle', 'Stair', 'Ramp', 'Column',
                     'Hole', 'AltitudeMarker', 'LeaveDescription', 'CrossDescription',
                     'BeaconMeasurement', 'RangingBeacon')
    else:
        submodels = ('POI', 'Area', 'AltitudeMarker', 'LeaveDescription', 'CrossDescription')

    return render(request, 'editor/space.html', {
        'levels': Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True),
        'level': space.level,
        'level_url': 'editor.spaces.list',
        'space': space,
        'can_edit_graph': request.user_permissions.can_access_base_mapdata,

        'child_models': [child_model(request, model_name, kwargs={'space': pk}, parent=space)
                         for model_name in submodels],
        'geometry_url': edit_utils.geometry_url,
    })


def get_changeset_exceeded(request):
    return request.user_permissions.max_changeset_changes <= len(request.changeset.as_operations)


@etag(editor_etag_func)
@accesses_mapdata
@sidebar_view
def edit(request, pk=None, model=None, level=None, space=None, on_top_of=None, explicit_edit=False, clone=False):
    if isinstance(model, str):
        model = apps.get_model(app_label="mapdata", model_name=model)

    changeset_exceeded = get_changeset_exceeded(request)

    related_name = model._meta.default_related_name

    can_edit_changeset = request.changeset.can_edit(request)

    obj = None
    edit_utils = DefaultEditUtils(request)
    if pk is not None:
        # Edit existing map item
        kwargs = {'pk': pk}
        qs = model.objects.all()
        if hasattr(model, 'q_for_request'):
            qs = qs.filter(model.q_for_request(request))

        utils_cls = DefaultEditUtils
        if level is not None:
            # parent object is a level
            kwargs.update({'level__pk': level})
            qs = qs.select_related('level')
            utils_cls = LevelChildEditUtils
        elif space is not None:
            # parent object is a space
            kwargs.update({'space__pk': space})
            qs = qs.select_related('space')
            utils_cls = SpaceChildEditUtils

        obj = get_object_or_404(qs, **kwargs)
        edit_utils = utils_cls.from_obj(obj, request)
    elif level is not None:
        level = get_object_or_404(Level.objects.filter(Level.q_for_request(request)), pk=level)
        edit_utils = LevelChildEditUtils(level, request)
    elif space is not None:
        space = get_object_or_404(Space.objects.filter(Space.q_for_request(request)), pk=space)
        edit_utils = SpaceChildEditUtils(space, request)
    elif on_top_of is not None:
        on_top_of = get_object_or_404(Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True),
                                      pk=on_top_of)

    brandnew = obj is None
    new = brandnew or clone
    if new and not edit_utils.can_create:
        raise PermissionDenied

    geometry_url = edit_utils.geometry_url
    if model.__name__ == 'Space' and not new:
        geometry_url = SpaceChildEditUtils(obj, request).geometry_url

    # noinspection PyProtectedMember
    ctx = {
        'path': request.path,
        'pk': pk,
        'model_name': model.__name__.lower(),
        'model_title': model._meta.verbose_name,
        'can_edit': can_edit_changeset,
        'brandnew': brandnew,
        'new': new,
        'clone': clone,
        'title': obj.title if obj else None,
        'geometry_url': geometry_url,
    }

    with suppress(FieldDoesNotExist):
        ctx.update({
            'geomtype': model._meta.get_field('geometry').geomtype,
        })

    space_id = None
    if model == Level:
        ctx.update({
            'level': None if new else obj,
            'back_url': reverse('editor.index') if new else reverse('editor.levels.detail', kwargs={'pk': pk}),
            'nozoom': True,
        })
        if not new:
            ctx.update({
                'on_top_of': obj.on_top_of,
            })
        elif on_top_of:
            ctx.update({
                'on_top_of': on_top_of,
                'back_url': reverse('editor.levels.detail', kwargs={'pk': on_top_of.pk}),
            })
    elif model == Space and not new:
        level = obj.level
        ctx.update({
            'level': obj.level,
            'back_url': reverse('editor.spaces.detail', kwargs={'level': obj.level.pk, 'pk': pk}),
            'nozoom': True,
        })
    elif model == Space and new:
        if not brandnew:
            level = obj.level
        ctx.update({
            'level': level,
            'back_url': reverse('editor.spaces.list', kwargs={'level': level.pk}),
            'nozoom': True,
        })
    elif hasattr(model, 'level') and 'Dynamic' not in model.__name__:
        if not brandnew:
            level = obj.level
        ctx.update({
            'level': level,
            'back_url': reverse('editor.'+related_name+'.list', kwargs={'level': level.pk}),
        })
    elif hasattr(model, 'space'):
        if not brandnew:
            space = obj.space
        space_id = space.pk
        ctx.update({
            'level': space.level,
            'back_url': reverse('editor.'+related_name+'.list', kwargs={'space': space.pk}),
        })
    else:
        kwargs = {}
        if level is not None:
            kwargs.update({'level': level})
        elif space is not None:
            kwargs.update({'space': space})

        kwargs.update(get_visible_spaces_kwargs(model, request))

        ctx.update({
            'back_url': reverse('.'.join(request.resolver_match.url_name.split('.')[:-1]+['list']), kwargs=kwargs),
        })

    nosave = False
    if changeset_exceeded:
        if new:
            messages.error(request, _('You can not create new objects because your changeset is full.'))
            return redirect(ctx['back_url'])
        elif obj.pk not in request.changeset.changes.objects.get(obj._meta.model_name, {}):
            messages.warning(request, _('You can not edit this object because your changeset is full.'))
            nosave = True

    ctx.update({
        'nosave': nosave
    })

    if brandnew:
        ctx.update({
            'nozoom': True
        })

    if new and model.__name__ == 'BeaconMeasurement' and not request.user.is_authenticated:
        messages.info(request, _('You need to log in to create Beacon Measurements.'))
        return redirect_to_login(request.path_info, 'editor.login')

    graph_form = None
    if model == Door and not new:
        door_geom = unwrap_geom(obj.geometry)
        spaces = {
            subspace.pk: subspace
            for subspace in Space.qs_for_request(request).filter(level=level).select_related('access_restriction')
            if subspace.geometry.intersects(door_geom)
        }
        edges = [
            edge
            for edge in GraphEdge.qs_for_request(request).filter(
                from_node__space__in=spaces, to_node__space__in=spaces
            ).select_related('from_node', 'to_node')
            if LineString((edge.from_node.coords, edge.to_node.coords)).intersects(door_geom)
        ]
        nodes = {}
        for edge in edges:
            nodes[edge.from_node.pk] = edge.from_node
            nodes[edge.to_node.pk] = edge.to_node
        edges = {(edge.from_node.pk, edge.to_node.pk): edge for edge in edges}
        for from_node, to_node in tuple(edges):
            if (to_node, from_node) not in edges:
                edges[(to_node, from_node)] = None
        ctx["door"] = {"spaces": spaces}

    if new and model == Stair:
        ExtraGeometryFormset = formset_factory(get_editor_geometry_form(model), extra=1, max_num=30)
    else:
        ExtraGeometryFormset = None

    error = None
    delete = getattr(request, 'is_delete', None)
    if request.method == 'POST' or (not new and delete):
        if nosave:
            messages.error(request, _('You can not edit this object because your changeset is full.'))
            return redirect(request.path)

        if not can_edit_changeset:
            messages.error(request, _('You can not edit changes on this changeset.'))
            return redirect(request.path)

        if not new and ((request.POST.get('delete') == '1' and delete is not False) or delete):
            # Delete this mapitem!
            if request.POST.get('delete_confirm') == '1' or delete:
                if request.changeset.can_edit(request):  # todo: move this somewhere else
                    obj.delete()
                else:
                    messages.error(request, _('You can not edit changes on this changeset.'))
                    return redirect(request.path)

                if model == Level:
                    if obj.on_top_of_id is not None:
                        redirect_to = reverse('editor.levels.detail', kwargs={'pk': obj.on_top_of_id})
                    else:
                        redirect_to = reverse('editor.index')
                elif model == Space:
                    redirect_to = reverse('editor.spaces.list', kwargs={'level': obj.level.pk})
                else:
                    redirect_to = ctx['back_url']
                messages.success(request, _('Object was successfully deleted.'))
                return redirect(redirect_to)
            ctx['obj_title'] = obj.title
            return render(request, 'editor/delete.html', ctx)

        json_body = getattr(request, 'json_body', None)
        data = json_body if json_body is not None else request.POST
        form = get_editor_form(model)(instance=model() if new else obj, data=data, is_json=json_body is not None,
                                      request=request, space_id=space_id,
                                      geometry_editable=edit_utils.can_access_child_base_mapdata)

        if "door" in ctx:
            graph_form = DoorGraphForm(request=request, spaces=spaces, nodes=nodes, edges=edges, data=data)
            ctx["door"]["form"] = graph_form

        extra_geometry_formset = ExtraGeometryFormset(data) if ExtraGeometryFormset else None

        if (form.is_valid()
                and (graph_form is None or graph_form.is_valid())
                and (extra_geometry_formset is None or extra_geometry_formset.is_valid())):
            # Update/create objects
            obj = form.save(commit=False)

            if level is not None:
                obj.level = level

            if space is not None:
                obj.space = space

            if on_top_of is not None:
                obj.on_top_of = on_top_of

            if request.changeset.can_edit(request):  # todo: move this somewhere else
                try:
                    obj.save()
                except IntegrityError:
                    messages.error(request, _('Duplicate entry.'))
                else:
                    if form.redirect_slugs is not None:
                        for slug in form.add_redirect_slugs:
                            obj.redirects.create(slug=slug)

                        for slug in form.remove_redirect_slugs:
                            obj.redirects.filter(slug=slug).delete()
                    if graph_form is not None:
                        graph_form.save()
                    form.save_m2m()
                    if extra_geometry_formset:
                        for extra_geometry_form in extra_geometry_formset:
                            if not extra_geometry_form.instance.geometry:
                                continue
                            obj.pk = None
                            obj._state.adding = True
                            obj.geometry = extra_geometry_form.instance.geometry
                            obj.save()
                    messages.success(request, _('Object was successfully saved.'))
                    if new and request.POST.get('addanother') == '1':
                        return redirect(request.path)
                    return redirect(ctx['back_url'])
            else:
                messages.error(request, _('You can not edit changes on this changeset.'))

    else:
        form = get_editor_form(model)(instance=obj, request=request, space_id=space_id,
                                      geometry_editable=edit_utils.can_access_child_base_mapdata)
        if "door" in ctx:
            graph_form = DoorGraphForm(request=request, spaces=spaces, nodes=nodes, edges=edges)
            ctx["door"]["form"] = graph_form

        extra_geometry_formset = ExtraGeometryFormset() if ExtraGeometryFormset else None

    ctx.update({
        'form': form,
        "extra_geometry_formset": extra_geometry_formset,
    })

    if not new and edit_utils.can_create:
        ctx.update({
            'clone_url': reverse(request.resolver_match.url_name.removesuffix('.edit')+".clone",
                                 kwargs=request.resolver_match.kwargs),
        })

    if model is AccessRestrictionGroup and request.user_permissions.can_access_base_mapdata:
        levels = list(Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True))
        ctx.update({
            "levels": levels,
            "level_geometry_urls": True,
            "access_restriction_select": True,
        })

    if request.resolver_match.url_name == "editor.stairs.staircase":
        ctx["space"] = space_id
        return render(request, 'editor/create_staircase.html', ctx)
    else:
        return render(request, 'editor/edit.html', ctx)


def get_visible_spaces(request):
    cache_key = 'editor:visible_spaces:%s:%s' % (
        request.changeset.raw_cache_key_by_changes,
        AccessPermission.cache_key_for_request(request, with_update=False)
    )
    visible_spaces = cache.get(cache_key, None)
    if visible_spaces is None:
        visible_spaces = tuple(Space.qs_for_request(request).values_list('pk', flat=True))
        cache.set(cache_key, visible_spaces, 900)
    return visible_spaces


def get_visible_spaces_kwargs(model, request):
    kwargs = {}
    if hasattr(model, 'target_space'):
        visible_spaces = get_visible_spaces(request)
        kwargs['target_space_id__in'] = visible_spaces
        if hasattr(model, 'origin_space'):
            kwargs['origin_space_id__in'] = visible_spaces
    return kwargs


@etag(editor_etag_func)
@accesses_mapdata
@sidebar_view
def list_objects(request, model=None, level=None, space=None, explicit_edit=False, bulk=False):
    if isinstance(model, str):
        model = apps.get_model(app_label="mapdata", model_name=model)

    resolver_match = getattr(request, 'sub_resolver_match', request.resolver_match)
    if not (resolver_match.url_name.endswith('.list') or resolver_match.url_name.endswith('.bulk')):
        raise ValueError('url_name does not end with .list')

    can_edit = request.changeset.can_edit(request)

    ctx = {
        'path': request.path,
        'model_name': model.__name__.lower(),
        'model_title': model._meta.verbose_name,
        'model_title_plural': model._meta.verbose_name_plural,
        'explicit_edit': explicit_edit,
    }

    queryset = model.objects.all().order_by('id')
    if hasattr(model, 'q_for_request'):
        queryset = queryset.filter(model.q_for_request(request))
    reverse_kwargs = {}

    add_cols = []

    if level is not None:
        reverse_kwargs['level'] = level
        level = get_object_or_404(Level.objects.filter(Level.q_for_request(request)), pk=level)
        queryset = queryset.filter(level=level).defer('geometry')
        edit_utils = LevelChildEditUtils(level, request)
        ctx.update({
            'back_url': reverse('editor.levels.detail', kwargs={'pk': level.pk}),
            'back_title': _('back to level'),
            'levels': Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True),
            'level': level,
            'level_url': resolver_match.url_name,
        })
    elif space is not None:
        reverse_kwargs['space'] = space
        sub_qs = Space.objects.filter(Space.q_for_request(request)).select_related('level').defer('geometry')
        space = get_object_or_404(sub_qs, pk=space)
        queryset = queryset.filter(space=space).filter(**get_visible_spaces_kwargs(model, request))
        edit_utils = SpaceChildEditUtils(space, request)

        with suppress(FieldDoesNotExist):
            model._meta.get_field('geometry')
            queryset = queryset.defer('geometry')

        with suppress(FieldDoesNotExist):
            model._meta.get_field('origin_space')
            queryset = queryset.select_related('origin_space')

        with suppress(FieldDoesNotExist):
            model._meta.get_field('target_space')
            queryset = queryset.select_related('target_space')

        with suppress(FieldDoesNotExist):
            model._meta.get_field('altitude')
            add_cols.append('altitude')
            queryset = queryset.order_by('altitude')

        ctx.update({
            'levels': Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True),
            'level': space.level,
            'level_url': 'editor.spaces.list',
            'space': space,
            'back_url': reverse('editor.spaces.detail', kwargs={'level': space.level.pk, 'pk': space.pk}),
            'back_title': _('back to space'),
        })
    else:
        edit_utils = DefaultEditUtils(request)

        with suppress(FieldDoesNotExist):
            model._meta.get_field('category')
            queryset = queryset.select_related('category')

        with suppress(FieldDoesNotExist):
            model._meta.get_field('priority')
            add_cols.append('priority')
            queryset = queryset.order_by('-priority')

        with suppress(FieldDoesNotExist):
            model._meta.get_field('altitude')
            add_cols.append('altitude')
            queryset = queryset.order_by('altitude')

        with suppress(FieldDoesNotExist):
            model._meta.get_field('groundaltitude')
            queryset = queryset.select_related('groundaltitude')
            queryset = queryset.order_by('groundaltitude__altitude')

        ctx.update({
            'back_url': reverse('editor.index'),
            'back_title': _('back to overview'),
        })

    if bulk:
        list_url = reverse(resolver_match.url_name[:-4]+"list", kwargs=reverse_kwargs)
        if get_changeset_exceeded(request):
            messages.error(request, _('You can not do bulk edits because your changeset is full.'))
            return redirect(request.path)

        if not request.changeset.can_edit(request):
            messages.error(request, _('You can not edit changes on this changeset.'))
            return redirect(request.path)

        action = None
        selected_ids = ()
        if request.method == 'POST':
            action = request.POST.get('action')
            selected_ids = frozenset(int(pk) for pk in request.POST.getlist("ids"))
            selected_queryset = queryset.filter(pk__in=selected_ids)

            objs = tuple(selected_queryset)
            if action == 'delete':
                form = ConfirmDeleteForm(data=request.POST)
                if form.is_valid() and form.cleaned_data["confirm"]:
                    selected_queryset.delete()
                    for obj in objs:
                        overlay.handle_pre_change_instance(sender=model, instance=obj)
                        overlay.handle_post_delete(sender=model, instance=obj)

                    messages.success(request, _('Objects were successfully deleted.'))
                    return redirect(request.path)

            elif isinstance(edit_utils, LevelChildEditUtils) and action == 'level':
                form = SelectLevelForm(request=request, data=request.POST)
                if form.is_valid():
                    level = Level.qs_for_request(request).get(pk=form.cleaned_data["level"])
                    selected_queryset.update(level=level)
                    for obj in objs:
                        obj.level = level
                        overlay.handle_pre_change_instance(sender=model, instance=obj)
                        overlay.handle_post_save(sender=model, instance=obj, created=False, update_fields=("level",))
                    messages.success(request, _('Objects were successfully moved to the selected level.'))
                    return redirect(request.path)

            elif isinstance(edit_utils, SpaceChildEditUtils) and action == 'space':
                form = SelectSpaceForm(request=request, data=request.POST)
                if form.is_valid():
                    space = Space.qs_for_request(request).get(pk=form.cleaned_data["space"])
                    selected_queryset.update(space=space)
                    for obj in objs:
                        obj.space = space
                        overlay.handle_pre_change_instance(sender=model, instance=obj)
                        overlay.handle_post_save(sender=model, instance=obj, created=False, update_fields=("space",))
                    messages.success(request, _('Objects were successfully moved to the selected space.'))
                    return redirect(request.path)

            else:
                raise ValueError

        ctx.update({
            'list_url': list_url,
            'selected_ids': selected_ids,
        })
        ctx["bulk_actions"] = bulk_actions = []
        if isinstance(edit_utils, LevelChildEditUtils):
            bulk_actions.append({
                "name": "level",
                "label": _("Move to level"),
                "form": SelectLevelForm(request=request, data=request.POST if action == "level" else {"level": level.pk})
            })
        if isinstance(edit_utils, SpaceChildEditUtils):
            bulk_actions.append({
                "name": "space",
                "label": _("Move to space"),
                "form": SelectSpaceForm(request=request, data=request.POST if action == "space" else {"space": space.pk})
            })
        bulk_actions.append({
            "name": "delete",
            "color": "danger",
            "label": _("Delete selected"),
            "form": ConfirmDeleteForm(data=request.POST if action == "space" else None)
        })
    else:
        ctx["bulk_url"] = reverse(resolver_match.url_name[:-4]+"bulk", kwargs=reverse_kwargs)

    edit_url_name = resolver_match.url_name[:-4]+('detail' if explicit_edit else 'edit')
    for obj in queryset:
        reverse_kwargs['pk'] = obj.pk
        obj.edit_url = reverse(edit_url_name, kwargs=reverse_kwargs)
        obj.add_cols = tuple(getattr(obj, col) for col in add_cols)
    reverse_kwargs.pop('pk', None)

    if model.__name__ == 'LocationGroup':
        grouped_objects = tuple(
            {
                'title': category.title_plural,
                'objects': tuple(obj for obj in queryset if obj.category_id == category.pk)
            }
            for category in LocationGroupCategory.objects.order_by('-priority')
        )
    else:
        grouped_objects = (
            {
                'objects': queryset,
            },
        )

    ctx.update({
        'can_create': edit_utils.can_create and can_edit,
        'geometry_url': edit_utils.geometry_url,
        'add_cols': add_cols,
        'create_url': reverse(resolver_match.url_name[:-4] + 'create', kwargs=reverse_kwargs),
        'grouped_objects': grouped_objects,
    })

    if model is AccessRestriction and request.user_permissions.can_access_base_mapdata:
        levels = list(Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True))
        ctx.update({
            "levels": levels,
            "level_geometry_urls": True,
        })

    return render(request, 'editor/list.html', ctx)


def connect_nodes(request, active_node, clicked_node, edge_settings_form):
    if not request.user_permissions.can_access_base_mapdata:
        raise PermissionDenied

    changeset_exceeded = get_changeset_exceeded(request)

    new_connections = []
    new_connections.append((active_node, clicked_node, False))
    if not edge_settings_form.cleaned_data['oneway']:
        new_connections.append((clicked_node, active_node, True))

    instance = edge_settings_form.instance
    for from_node, to_node, is_reverse in new_connections:
        existing = from_node.edges_from_here.filter(to_node=to_node).first()

        if (changeset_exceeded and
                (not existing or existing.pk not in request.changeset.changes.objects.get('graphedge', {}))):
            messages.error(request, _('Could not edit edge because your changeset is full.'))
            return
        if existing is None:
            instance.pk = None
            instance.from_node = from_node
            instance.to_node = to_node
            instance.save()
            messages.success(request, _('Reverse edge created.') if is_reverse else _('Edge created.'))
        elif existing.waytype == instance.waytype and existing.access_restriction == instance.access_restriction:
            existing.delete()
            messages.success(request, _('Reverse edge deleted.') if is_reverse else _('Edge deleted.'))
        else:
            existing.waytype = instance.waytype
            existing.access_restriction = instance.access_restriction
            existing.save()
            messages.success(request, _('Reverse edge overwritten.') if is_reverse else _('Edge overwritten.'))


@etag(editor_etag_func)
@accesses_mapdata
@sidebar_view
def graph_edit(request, level=None, space=None):
    if not request.user_permissions.can_access_base_mapdata:
        raise PermissionDenied

    can_edit = request.changeset.can_edit(request)

    ctx = {
        'path': request.path,
        'can_edit': can_edit,
        'levels': Level.objects.filter(Level.q_for_request(request), on_top_of__isnull=True),
        'level_url': 'editor.levels.graph',
    }

    create_nodes = False

    if level is not None:
        level = get_object_or_404(Level.objects.filter(Level.q_for_request(request)), pk=level)
        ctx.update({
            'back_url': reverse('editor.levels.detail', kwargs={'pk': level.pk}),
            'back_title': _('back to level'),
            'level': level,
            'geometry_url': '/api/v2/editor/geometries/level/'+str(level.primary_level_pk),
        })
    elif space is not None:
        queryset = Space.objects.filter(Space.q_for_request(request)).select_related('level').defer('geometry')
        space = get_object_or_404(queryset, pk=space)
        level = space.level
        ctx.update({
            'space': space,
            'level': space.level,
            'back_url': reverse('editor.spaces.detail', kwargs={'level': level.pk, 'pk': space.pk}),
            'back_title': _('back to space'),
            'parent_url': reverse('editor.levels.graph', kwargs={'level': level.pk}),
            'parent_title': _('to level graph'),
            'geometry_url': '/api/v2/editor/geometries/space/'+str(space.pk),
        })
        create_nodes = True

    if request.method == 'POST':
        changeset_exceeded = get_changeset_exceeded(request)

        if request.POST.get('delete') == '1':
            # Delete this graphnode!
            node = get_object_or_404(GraphNode, pk=request.POST.get('pk'))

            if changeset_exceeded and node.pk not in request.changeset.changes.objects.get('graphnode', {}):
                messages.error(request, _('You can not delete this graph node because your changeset is full.'))
                return redirect(request.path)

            if request.POST.get('delete_confirm') == '1':
                if request.changeset.can_edit(request):  # todo: move this somewhere else
                    node.edges_from_here.all().delete()
                    node.edges_to_here.all().delete()
                    node.delete()
                else:
                    messages.error(request, _('You can not edit changes on this changeset.'))
                    return redirect(request.path)
                messages.success(request, _('Graph Node was successfully deleted.'))
                return redirect(request.path)
            return render(request, 'editor/delete.html', {
                'model_title': GraphNode._meta.verbose_name,
                'pk': node.pk,
                'obj_title': node.title
            })

        permissions = AccessPermission.get_for_request(request) | {None}
        edge_settings_form = GraphEdgeSettingsForm(instance=GraphEdge(), request=request, data=request.POST)
        graph_action_form = GraphEditorActionForm(request=request, allow_clicked_position=create_nodes,
                                                  data=request.POST)
        if edge_settings_form.is_valid() and graph_action_form.is_valid():
            goto_space = graph_action_form.cleaned_data['goto_space']
            if goto_space is not None:
                return redirect(reverse('editor.spaces.graph', kwargs={'space': goto_space.pk}))

            set_active_node = False
            active_node = graph_action_form.cleaned_data['active_node']
            clicked_node = graph_action_form.cleaned_data['clicked_node']
            clicked_position = graph_action_form.cleaned_data.get('clicked_position')
            if clicked_node is not None and clicked_position is None:
                if active_node is None:
                    active_node = clicked_node
                    set_active_node = True
                elif active_node == clicked_node:
                    active_node = None
                    set_active_node = True
                else:
                    if request.changeset.can_edit(request):  # todo: move this somewhere else
                        connect_nodes(request, active_node, clicked_node, edge_settings_form)
                        active_node = clicked_node if edge_settings_form.cleaned_data['activate_next'] else None
                        set_active_node = True
                    else:
                        messages.error(request, _('You can not edit changes on this changeset.'))

            elif (clicked_node is None and clicked_position is not None and
                  active_node is None and space.geometry.contains(clicked_position)):

                if changeset_exceeded:
                    messages.error(request, _('You can not add graph nodes because your changeset is full.'))
                    return redirect(request.path)

                if request.changeset.can_edit(request):  # todo: move this somewhere else
                    node = GraphNode(space=space, geometry=clicked_position)
                    node.save()
                    messages.success(request, _('New graph node created.'))

                    active_node = None
                    set_active_node = True
                else:
                    messages.error(request, _('You can not edit changes on this changeset.'))

            if set_active_node:
                connections = {}
                if active_node:
                    for self_node, other_node in (('from_node', 'to_node'), ('to_node', 'from_node')):
                        conn_qs = GraphEdge.objects.filter(Q(**{self_node+'__pk': active_node.pk}))
                        conn_qs = conn_qs.select_related(other_node+'__space', other_node+'__space__level',
                                                         'waytype', 'access_restriction')

                        for edge in conn_qs:
                            edge.other_node = getattr(edge, other_node)
                            if (edge.other_node.space.access_restriction_id not in permissions
                                    or edge.other_node.space.level.access_restriction_id not in permissions):
                                continue
                            connections.setdefault(edge.other_node.space_id, []).append(edge)
                    connections = sorted(
                        connections.values(),
                        key=lambda c: (c[0].other_node.space.level == level,
                                       c[0].other_node.space == space,
                                       c[0].other_node.space.level.base_altitude)
                    )
                ctx.update({
                    'set_active_node': set_active_node,
                    'active_node': active_node,
                    'active_node_connections': connections,
                })
    else:
        edge_settings_form = GraphEdgeSettingsForm(request=request)

    graph_action_form = GraphEditorActionForm(request=request, allow_clicked_position=create_nodes)

    ctx.update({
        'edge_settings_form': edge_settings_form,
        'graph_action_form': graph_action_form,
        'create_nodes': create_nodes,
    })

    return render(request, 'editor/graph.html', ctx)


def sourceimage(request, filename):
    if not request.user_permissions.sources_access:
        raise PermissionDenied

    if not can_access_editor(request):
        return PermissionDenied

    try:
        return HttpResponse(open(settings.SOURCES_ROOT / filename, 'rb'),
                            content_type=mimetypes.guess_type(filename)[0])
    except FileNotFoundError:
        raise Http404
