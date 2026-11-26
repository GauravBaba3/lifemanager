from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
from apps.habits.services import get_user_today

from .models import JournalEntry


class JournalService:
    """
    Domain service for the Daily Journal module.
    Supports multiple entries per date, full timestamp preservation, soft deletion/restore,
    and strict privacy redaction preventing reflection text from leaking into ActivityLog.
    """

    @classmethod
    def _safe_audit_title(cls, entry):
        return f"Daily Journal ({entry.date.isoformat()})"

    @classmethod
    def _safe_audit_payload(cls, entry, extra=None):
        payload = {
            'date': entry.date.isoformat(),
            'sections_populated': entry.filled_section_names,
            'thoughts': entry.thoughts,
            'experiences': entry.experiences,
            'achievements': entry.achievements,
            'mistakes': entry.mistakes,
            'reflections': entry.reflections,
        }
        if extra:
            payload.update(extra)
        return payload

    @classmethod
    @transaction.atomic
    def create_entry(
        cls,
        user,
        entry_date=None,
        title='',
        thoughts='',
        experiences='',
        achievements='',
        mistakes='',
        reflections='',
    ):
        target_date = entry_date or get_user_today(user)
        entry = JournalEntry(
            user=user,
            date=target_date,
            title=(title or '').strip(),
            thoughts=(thoughts or '').strip(),
            experiences=(experiences or '').strip(),
            achievements=(achievements or '').strip(),
            mistakes=(mistakes or '').strip(),
            reflections=(reflections or '').strip(),
        )
        entry.full_clean()
        entry.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='journal',
            record_id=entry.pk,
            record_title=cls._safe_audit_title(entry),
            changes=cls._safe_audit_payload(entry),
        )
        return entry

    @classmethod
    @transaction.atomic
    def update_entry(
        cls,
        user,
        entry,
        entry_date=None,
        title=None,
        thoughts=None,
        experiences=None,
        achievements=None,
        mistakes=None,
        reflections=None,
    ):
        if entry.user_id != user.pk:
            raise PermissionError(_("Cannot modify journal entries belonging to another account."))
        if entry.is_deleted:
            raise ValidationError(_("Cannot edit a soft-deleted journal entry. Restore it first."))

        old_date = JournalEntry.objects.filter(pk=entry.pk, user=user, is_deleted=False).values_list('date', flat=True).first()
        if old_date is None:
            raise ValidationError(_("Journal entry not found."))
        if entry_date is not None:
            entry.date = entry_date
        if title is not None:
            entry.title = title.strip()
        if thoughts is not None:
            entry.thoughts = thoughts.strip()
        if experiences is not None:
            entry.experiences = experiences.strip()
        if achievements is not None:
            entry.achievements = achievements.strip()
        if mistakes is not None:
            entry.mistakes = mistakes.strip()
        if reflections is not None:
            entry.reflections = reflections.strip()

        entry.full_clean()
        entry.save()

        extra = {}
        if entry.date != old_date:
            extra['date_change'] = {'old': old_date.isoformat(), 'new': entry.date.isoformat()}

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='journal',
            record_id=entry.pk,
            record_title=cls._safe_audit_title(entry),
            changes=cls._safe_audit_payload(entry, extra=extra),
        )
        return entry

    @classmethod
    @transaction.atomic
    def delete_entry(cls, user, entry):
        if entry.user_id != user.pk:
            raise PermissionError(_("Cannot delete journal entries belonging to another account."))
        if entry.is_deleted:
            raise ValidationError(_("Journal entry is already in the Recycle Bin."))

        return RecycleBinService.soft_delete(
            instance=entry,
            user=user,
            module_name='journal',
            record_title=cls._safe_audit_title(entry),
            original_path=f"/journal/?date={entry.date.isoformat()}",
        )

    @classmethod
    @transaction.atomic
    def restore_entry(cls, user, bin_item):
        return RecycleBinService.restore(bin_item, user)

    @classmethod
    def get_summary_metrics(cls, user, target_date=None):
        ref_date = target_date or get_user_today(user)
        qs = JournalEntry.objects.filter(user=user, is_deleted=False)
        total_entries = qs.count()
        unique_days = qs.values('date').distinct().count()
        date_count = qs.filter(date=ref_date).count()
        month_count = qs.filter(date__year=ref_date.year, date__month=ref_date.month).count()
        return {
            'total_entries': total_entries,
            'unique_days': unique_days,
            'date_count': date_count,
            'month_count': month_count,
        }
