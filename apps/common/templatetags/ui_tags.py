from django import template

register = template.Library()


def _is_nonempty(value):
    if value in (None, False, ''):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


@register.simple_tag(takes_context=True)
def count_filters(context, *fields, **defaults):
    """Count active filter context values, ignoring empty strings/None/False and matching defaults."""
    count = 0
    for field in fields:
        if _is_nonempty(context.get(field)):
            count += 1
    for field, default in defaults.items():
        value = context.get(field)
        if _is_nonempty(value) and str(value).strip() != str(default).strip():
            count += 1
    return count
