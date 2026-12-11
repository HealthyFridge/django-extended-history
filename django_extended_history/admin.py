import base64
import json
import logging
from contextlib import nullcontext
from typing import Any

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.admin.utils import construct_change_message
from django.contrib.auth.models import Permission
from django.core import serializers
from django.core.files import File
from django.db import models
from django.db.models import Q
from django.urls import NoReverseMatch, reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from django.utils.translation import override as translation_override
from json2html import json2html

PASSWORD_MASK = "*****"
HISTORY_LANGUAGE = getattr(settings, 'DJANGO_EXTENDED_HISTORY_LANGUAGE', None)


def _translation_override():
    return translation_override(HISTORY_LANGUAGE) if HISTORY_LANGUAGE is not None else nullcontext()


logger = logging.getLogger(__name__)


def safe_pk(pk: Any):
    """Return a representation of the primary key that is safe to be serialized to JSON later."""
    return pk if isinstance(pk, (int, str, bytes, bytearray)) else str(pk)


def _display_new_value(value):
    """Return a display string for a cleaned form value.

    A File's own ``__str__`` is not its name for every subclass (``ContentFile`` returns "Raw content"), so files are shown by name.
    """
    if isinstance(value, File):
        return value.name or str(value)
    return str(value)


def _resolve_old_value(field_obj, initial_value):
    """Return a display representation of a field's initial value.

    - M2M (initial is a list of instances): returns {"removed": [...], "added": []} placeholder
      so callers can diff against new values.
    - FK (field has a queryset, initial is a scalar PK): returns {"pk": ..., "object": str}
    - Plain field: returns str(initial_value)
    """
    if initial_value is None:
        return str(initial_value)
    if hasattr(field_obj, 'queryset'):
        if isinstance(initial_value, list):
            # M2M: initial is a list of model instances
            return [{"pk": safe_pk(item.pk), "object": str(item)} for item in initial_value]
        # FK: initial is a scalar PK
        return str(field_obj.queryset.filter(pk=initial_value).first())
    return str(initial_value)


class DjangoExtendedHistory:
    object_history_template = 'object_history.html'

    def log_addition(self, request, obj, message):
        with _translation_override():
            return super().log_addition(request, obj, message)

    def log_change(self, request, obj, message):
        with _translation_override():
            return super().log_change(request, obj, message)

    # Deprecated in Django 5.1. Keep until end-of-support for Django 4.2 LTS (April 2026)
    def log_deletion(self, request, obj, object_repr):
        """
        Log that an object will be deleted. Note that this method must be
        called before the deletion.

        The default implementation creates an admin LogEntry object.
        """
        from django.contrib.admin.options import get_content_type_for_model

        data = serializers.serialize("json", [obj], use_natural_foreign_keys=True)

        with _translation_override():
            return LogEntry.objects.log_action(
                user_id=request.user.pk,
                content_type_id=get_content_type_for_model(obj).pk,
                object_id=obj.pk,
                object_repr=object_repr,
                action_flag=DELETION,
                change_message=data,
            )

    def log_deletions(self, request, queryset):
        """
        Log that objects will be deleted. Note that this method must be
        called before the deletion.

        The default implementation creates admin LogEntry objects.
        """
        with _translation_override():
            return [
                LogEntry.objects.log_actions(
                    user_id=request.user.pk,
                    queryset=[obj],
                    action_flag=DELETION,
                    change_message=serializers.serialize("json", [obj], use_natural_foreign_keys=True),
                    single_object=True,
                )
                for obj in queryset
            ]

    def construct_change_message(self, request, form, formsets, add=False):  # noqa: PLR0912
        # Force changed_data to be cached with the request locale before switching.
        # DecimalField.to_python() is locale-sensitive; evaluating inside the override
        # causes it to fail on NL-formatted input (e.g. '45,00'), which makes
        # has_changed() return True via the ValidationError branch — a false positive.
        form.changed_data  # noqa: B018
        if formsets:
            for formset in formsets:
                formset.changed_objects  # noqa: B018
                formset.new_objects  # noqa: B018
                formset.deleted_objects  # noqa: B018
        with _translation_override():
            return self._do_construct_change_message(request, form, formsets, add)

    def _do_construct_change_message(self, request, form, formsets, add=False):  # noqa: PLR0912
        # First create the default LogEntry message
        change_message = construct_change_message(form, formsets, add)
        # Now add extra audit details
        change_details = []

        try:
            if form.changed_data:
                for field in form.changed_data:
                    field_values = {}
                    old_values = {}
                    new_values = {}
                    old_pks = []
                    if not add and form.initial and field in form.initial:
                        if form.initial[field] is not None and hasattr(form.fields[field], 'queryset'):
                            if isinstance(form.initial[field], list):
                                # is manytomany
                                old_pks = [item.pk for item in form.initial[field]]
                            else:
                                old_values["pk"] = safe_pk(form.initial[field])
                                old_values["object"] = _resolve_old_value(form.fields[field], form.initial[field])
                        elif hasattr(form.fields[field].widget, 'input_type') and form.fields[field].widget.input_type == "password":
                            old_values["value"] = PASSWORD_MASK
                        else:
                            old_values["value"] = str(form.initial[field])

                    if field in form.cleaned_data:
                        if isinstance(form.cleaned_data[field], models.query.QuerySet):
                            # is manytomany
                            new_instances = list(form.cleaned_data[field].all())
                            new_pks = [item.pk for item in new_instances]
                            removed_pks = [item for item in old_pks if item not in new_pks]
                            removed_objects = form.fields[field].queryset.query.model.objects.filter(pk__in=removed_pks)
                            removed = [{"pk": safe_pk(item.pk), "object": str(item)} for item in removed_objects]
                            if removed:
                                field_values["removed"] = removed

                            added_pks = [item for item in new_pks if item not in old_pks]
                            added = [({"pk": safe_pk(item.pk), "object": str(item)}) for item in new_instances if item.pk in added_pks]
                            if added:
                                field_values["added"] = added
                        else:
                            if hasattr(form.cleaned_data[field], 'pk'):
                                new_values["pk"] = safe_pk(form.cleaned_data[field].pk)
                                new_values["object"] = str(form.cleaned_data[field])
                            elif hasattr(form.fields[field].widget, 'input_type') and form.fields[field].widget.input_type == "password":
                                new_values["value"] = PASSWORD_MASK
                            else:
                                new_values["value"] = _display_new_value(form.cleaned_data[field])
                            field_values = {"new": new_values}

                        if not add:
                            field_values.update({"old": old_values})

                    change_details.append({field: field_values})

                change_message.append({"details": change_details})

            if formsets:
                for formset in formsets:
                    added_form_list = []
                    if formset.new_objects:
                        for added_object in formset.new_objects:
                            added_fields_list = []
                            for field in formset.form.base_fields:
                                new_value = str(getattr(added_object, field, ""))
                                added_fields_list.append({field: {"new": new_value}})
                            added_form_list.append({str(added_object._meta.model_name): str(added_object), "fields": added_fields_list})
                        change_message.append({"added related": added_form_list})

                    changed_form_set = []
                    if formset.changed_objects:
                        for changed_object, changed_fields in formset.changed_objects:
                            change_form_list = []
                            for initial_form in formset.initial_forms:

                                changed_fields_list = []
                                if initial_form.instance != changed_object:
                                    continue

                                for field in changed_fields:
                                    old_resolved = _resolve_old_value(initial_form.fields[field], initial_form.initial[field])
                                    if isinstance(old_resolved, list):
                                        # M2M: diff old instances against new instances
                                        old_pks = [item["pk"] for item in old_resolved]
                                        new_instances = list(initial_form.cleaned_data[field])
                                        new_pks = [safe_pk(item.pk) for item in new_instances]
                                        removed = [e for e in old_resolved if e["pk"] not in new_pks]
                                        added = [{"pk": safe_pk(item.pk), "object": str(item)} for item in new_instances if safe_pk(item.pk) not in old_pks]
                                        changed_field_content = {}
                                        if removed:
                                            changed_field_content["removed"] = removed
                                        if added:
                                            changed_field_content["added"] = added
                                    else:
                                        changed_field_content = {"old": old_resolved, "new": _display_new_value(initial_form.cleaned_data[field])}
                                    changed_fields_list.append({field: changed_field_content})

                                change_form_list.append({str(changed_object._meta.model_name): str(changed_object), "fields": changed_fields_list})

                            changed_form_set.append(change_form_list)

                        change_message.append({"changed related": changed_form_set})

                    deleted_form_set = []
                    if formset.deleted_objects:
                        for deleted_object in formset.deleted_objects:
                            deleted_form_list = []
                            for initial_form in formset.initial_forms:

                                deleted_fields_list = []
                                if initial_form.instance != deleted_object:
                                    continue

                                for field in initial_form.instance._meta.fields:
                                    if not isinstance(field, (models.AutoField, models.BigAutoField, models.SmallAutoField)):
                                        if isinstance(field, models.BinaryField):
                                            old_value = base64.b64encode(getattr(deleted_object, field.name)).decode('utf-8')
                                        else:
                                            old_value = str(getattr(deleted_object, field.name))

                                        deleted_field_content = {"old": old_value}
                                        deleted_fields_list.append({field.name: deleted_field_content})

                                deleted_form_list.append({str(deleted_object._meta.model_name): str(deleted_object), "fields": deleted_fields_list})

                            deleted_form_set.append(deleted_form_list)

                        change_message.append({"deleted related": deleted_form_set})

        except Exception:
            # Log exception and continue
            logger.exception("Error creating extended change message. Please create an issue https://github.com/HealthyFridge/django-extended-history/issues/new")
            messages.warning(request, "Extended logging failed. Created a standard log entry instead. See system logs for error details.")

        return change_message


class LogEntryAdmin(admin.ModelAdmin):
    date_hierarchy = 'action_time'

    list_display = ['action_time', 'user', 'action_flag', 'content_type', 'get_url_to_obj']
    exclude = ['change_message', 'object_id', 'object_repr',]
    list_filter = ['action_time', 'action_flag', ('user', admin.RelatedOnlyFieldListFilter)]
    readonly_fields = ['action_time', 'user', 'action_flag', 'content_type', 'get_url_to_obj', 'get_change_message']
    search_fields = ['object_repr', 'change_message']

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        queryset = queryset.select_related('content_type', 'user')  # Optimize related lookups
        
        if not request.user.is_superuser:
            # Get all permitted content types in a single query
            permitted_content_types = Permission.objects.filter(
                Q(group__user=request.user) | Q(user=request.user)
            ).values_list('content_type', flat=True).distinct()
            
            # Filter with the prefetched content types
            # Please note: does not check for object-level permissions
            queryset = queryset.filter(content_type__in=permitted_content_types)
            
        return queryset.defer('change_message')

    @admin.display(description=_('change message'))
    def get_change_message(self, obj):
        cm: str = obj.change_message
        if cm and cm[0] == "[":
            try:
                cm = mark_safe(json2html.convert(json=cm))  # type: ignore
            except json.JSONDecodeError:
                pass
        return cm

    @admin.display(description=_('object repr'))
    def get_url_to_obj(self, obj):
        if obj.content_type and obj.object_id:
            try:
                change_url = reverse(f'admin:{obj.content_type.app_label}_{obj.content_type.model}_change', args=(obj.object_id,))
                return format_html('<a href="{}">{}</a>', change_url, obj.object_repr)
            except NoReverseMatch:
                pass
        return obj.object_repr

    def has_delete_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


admin.site.register(LogEntry, LogEntryAdmin)
