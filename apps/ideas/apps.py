from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class IdeasConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.ideas'
    verbose_name = _('Ideas Management')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import Idea, IdeaCategory

            search_registry.register(
                model_class=Idea,
                search_fields=['title', 'description', 'category_name_snapshot', 'tags__name'],
                title_field='title',
                url_name='ideas:detail',
                module_name='ideas',
                badge_text='Idea',
                date_field='updated_at',
                description_field=lambda i: f"[{i.get_status_display()}] {i.excerpt}",
            )
            search_registry.register(
                model_class=IdeaCategory,
                search_fields=['name', 'description'],
                title_field='name',
                url_name='ideas:categories',
                module_name='ideas',
                badge_text='Idea Category',
                description_field='description',
            )
        except Exception:
            pass
