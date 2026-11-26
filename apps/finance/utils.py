import calendar
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


def format_indian_number(value):
    """
    Formats a numeric value using Indian numbering separators (e.g. 1,25,000.00).
    """
    if value is None or value == '':
        dec = Decimal('0.00')
    else:
        try:
            dec = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            dec = Decimal('0.00')

    sign = '-' if dec < 0 else ''
    dec = abs(dec).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    int_part, frac_part = f"{dec:.2f}".split('.')

    if len(int_part) <= 3:
        grouped = int_part
    else:
        last3 = int_part[-3:]
        rest = int_part[:-3]
        pairs = []
        while len(rest) > 2:
            pairs.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            pairs.append(rest)
        grouped = ','.join(reversed(pairs)) + ',' + last3

    return f"{sign}{grouped}.{frac_part}"


def format_inr(value, include_symbol=True):
    formatted = format_indian_number(value)
    if not include_symbol:
        return formatted
    if formatted.startswith('-'):
        return f"-₹{formatted[1:]}"
    return f"₹{formatted}"


def get_user_first_day_of_week(user):
    """
    Returns Python weekday integer (0=Monday .. 6=Sunday) configured on user.settings.
    """
    settings_obj = getattr(user, 'settings', None)
    if settings_obj is not None and settings_obj.first_day_of_week is not None:
        return int(settings_obj.first_day_of_week) % 7
    return 0


def get_week_bounds(anchor_date, first_day_of_week=0):
    """
    Computes inclusive (week_start, week_end) covering anchor_date respecting custom week start day.
    """
    offset = (anchor_date.weekday() - int(first_day_of_week)) % 7
    start = anchor_date - timedelta(days=offset)
    end = start + timedelta(days=6)
    return start, end


def get_month_bounds(anchor_date):
    """
    Computes inclusive (month_start, month_end) for the calendar month of anchor_date.
    """
    start = anchor_date.replace(day=1)
    _, last_day = calendar.monthrange(anchor_date.year, anchor_date.month)
    end = anchor_date.replace(day=last_day)
    return start, end
