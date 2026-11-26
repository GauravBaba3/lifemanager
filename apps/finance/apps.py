from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


def _tx_search_title(tx):
    return tx.safe_title


class FinanceConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.finance'
    verbose_name = _('Personal Finance Management')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import DebtRecord, SavingsGoal, Transaction

            search_registry.register(
                model_class=Transaction,
                search_fields=['category_name_snapshot', 'payment_method_name_snapshot', 'description'],
                title_field='safe_title',
                url_name='finance:transaction_detail',
                module_name='finance',
                badge_text='Transaction',
                date_field='date',
                description_field=lambda tx: f"{tx.formatted_amount} via {tx.effective_payment_method}",
            )
            search_registry.register(
                model_class=SavingsGoal,
                search_fields=['name', 'description'],
                title_field='name',
                url_name='finance:savings_detail',
                module_name='finance',
                badge_text='Savings Goal',
                date_field='target_date',
                description_field=lambda g: f"{g.formatted_current} / {g.formatted_target} ({g.progress_percentage}%)",
            )
            search_registry.register(
                model_class=DebtRecord,
                search_fields=['person_name', 'description'],
                title_field='person_name',
                url_name='finance:debt_detail',
                module_name='finance',
                badge_text='Debt Record',
                date_field='date',
                description_field=lambda d: f"{d.get_debt_type_display()} • Outstanding: {d.formatted_outstanding} ({d.get_status_display()})",
            )
        except Exception:
            pass
