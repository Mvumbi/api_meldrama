from django import template

register = template.Library()


@register.filter
def money(value):
    """12500 -> « 12 500 »."""
    try:
        return f"{int(value or 0):,}".replace(",", " ")
    except (TypeError, ValueError):
        return value
