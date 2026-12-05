"""Site-wide Django admin defaults that keep every admin page usable on production data.

Applied once from ``CoreConfig.ready`` after every app's ``admin.py`` has been
imported (``django.contrib.admin`` autodiscovers before ``core`` is ready).

* **ID inputs for relations.** A foreign key rendered as a ``<select>`` loads
  every row of the related table, and ``__str__`` for each. On production,
  run steps, keywords, users and Gmail threads made change pages 1-4 MB and
  several timed out at the gateway (502). Every editable foreign key and
  many-to-many field that an admin has not already given a widget
  (``autocomplete_fields``, ``radio_fields``, ``filter_horizontal`` or
  ``filter_vertical``) or made read-only now uses ``raw_id_fields``: an ID box
  with a lookup popup and the current object's name.
* **No Add button on read-only records.** When every field of a model is in
  ``readonly_fields``, the Add form is empty and saving it either fails on a
  required field or writes a meaningless row. Such admins drop the Add button,
  unless the admin decides ``has_add_permission`` itself.
"""

from __future__ import annotations

from django.contrib import admin
from django.db import models


def _covered(model_admin) -> set[str]:
    radio = getattr(model_admin, "radio_fields", None) or {}
    return (
        set(model_admin.raw_id_fields or ())
        | set(getattr(model_admin, "autocomplete_fields", ()) or ())
        | set(radio)
        | set(getattr(model_admin, "filter_horizontal", ()) or ())
        | set(getattr(model_admin, "filter_vertical", ()) or ())
        | {name for name in (model_admin.readonly_fields or ()) if isinstance(name, str)}
        | set(getattr(model_admin, "exclude", None) or ())
    )


def relation_fields_needing_id_inputs(model, model_admin) -> list[str]:
    """Editable FK / M2M fields on ``model`` that would render as a full ``<select>``."""

    covered = _covered(model_admin)
    names = []
    for field in model._meta.get_fields():
        if not getattr(field, "editable", False) or field.auto_created or not field.concrete:
            continue
        if isinstance(field, models.ForeignKey):
            pass
        elif isinstance(field, models.ManyToManyField):
            if not field.remote_field.through._meta.auto_created:
                continue
        else:
            continue
        if field.name not in covered:
            names.append(field.name)
    return names


def _use_id_inputs(target, model) -> None:
    missing = relation_fields_needing_id_inputs(model, target)
    if missing:
        target.raw_id_fields = tuple(target.raw_id_fields or ()) + tuple(missing)


def is_fully_read_only(model, model_admin) -> bool:
    """Whether every editable field of ``model`` is in the admin's static ``readonly_fields``."""

    readonly = {name for name in (model_admin.readonly_fields or ()) if isinstance(name, str)}
    editable = [
        field.name
        for field in list(model._meta.fields) + list(model._meta.many_to_many)
        if field.editable and not field.primary_key
    ]
    return bool(editable) and all(name in readonly for name in editable)


def _no_add(request, obj=None):
    return False


def apply(site: admin.AdminSite = admin.site) -> None:
    for model, model_admin in list(site._registry.items()):
        _use_id_inputs(model_admin, model)
        for inline in model_admin.inlines or ():
            # Inline classes are shared; patch the class once.
            if not getattr(inline, "_mlai_id_inputs_applied", False):
                _use_id_inputs(inline, inline.model)
                inline._mlai_id_inputs_applied = True
        add_is_default = type(model_admin).has_add_permission is admin.ModelAdmin.has_add_permission
        if add_is_default and is_fully_read_only(model, model_admin):
            model_admin.has_add_permission = _no_add
