def user_preferences(request):
    """
    Context processor injecting active user preferences (theme, formats, currency, browser notifications) into templates.
    """
    if request.user.is_authenticated:
        settings = getattr(request.user, 'settings', None)
        if settings:
            return {
                'user_theme': settings.theme,
                'user_timezone': settings.timezone,
                'user_currency_symbol': settings.currency_symbol,
                'user_date_format': settings.date_format,
                'user_time_format': settings.time_format,
                'user_first_day_of_week': settings.first_day_of_week,
                'user_browser_notifications_enabled': bool(settings.enable_browser_notifications),
            }
    return {
        'user_theme': 'system',
        'user_timezone': 'Asia/Kolkata',
        'user_currency_symbol': '₹',
        'user_date_format': 'DD/MM/YYYY',
        'user_time_format': '12h',
        'user_first_day_of_week': 0,
        'user_browser_notifications_enabled': False,
    }
