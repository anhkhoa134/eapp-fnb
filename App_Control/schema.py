"""Sinh mô tả trường của gói từ Model._meta để eapp-hub tự dựng form (kế hoạch eapp-hub mục 4.3)."""
from django.db import models

from .base import jsonable

TYPE_MAP = (
    (models.BooleanField, "bool"),
    (models.DecimalField, "decimal"),
    (models.IntegerField, "int"),  # gồm Positive*/BigInteger/SmallInteger
    (models.JSONField, "json"),
    (models.TextField, "longtext"),
    (models.CharField, "text"),  # gồm SlugField
)


def field_type(field, group):
    for cls, name in TYPE_MAP:
        if isinstance(field, cls):
            if group == "price" and name in {"decimal", "int"}:
                return "money"
            return name
    return "text"


def describe_field(model, name, group, override=None):
    field = model._meta.get_field(name)
    item = {
        "name": name,
        "label": str(field.verbose_name),
        "type": field_type(field, group),
        "group": group,
        "help": str(field.help_text or ""),
        "nullable": bool(field.null),
        "editable": bool(field.editable),
    }
    if item["type"] in {"int", "money"} and field.null:
        item["null_means"] = "unlimited" if group == "limit" else "empty"
    if field.choices:
        item["choices"] = [{"value": v, "label": str(label)} for v, label in field.choices]
    if isinstance(field, models.CharField) and field.max_length:
        item["max_length"] = field.max_length
    item.update(override or {})
    return item


def plan_schema(adapter):
    model = adapter.plan_model
    return [describe_field(model, *entry) if len(entry) == 3 else describe_field(model, *entry, None) for entry in adapter.plan_fields]


def plan_values(adapter, plan):
    return {entry[0]: jsonable(getattr(plan, entry[0])) for entry in adapter.plan_fields}
