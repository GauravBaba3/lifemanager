from .services import TimeTrackingService


def active_timer_context(request):
    """
    Injects live running/paused timer state and browser notification preference
    so every authenticated page displays persistent timer status.
    """
    if request.user.is_authenticated:
        session = TimeTrackingService.get_active_timer(request.user)
        state = TimeTrackingService.serialize_timer_state(request.user, session=session)
        settings_obj = getattr(request.user, 'settings', None)
        return {
            'global_active_timer': session,
            'global_timer_state': state,
            'user_browser_notifications_enabled': bool(
                settings_obj and settings_obj.enable_browser_notifications
            ),
        }
    return {
        'global_active_timer': None,
        'global_timer_state': {'has_timer': False},
        'user_browser_notifications_enabled': False,
    }
