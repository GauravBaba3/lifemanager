"""Idempotent offline mutation sync service with UUIDv4 receipt deduplication and 30-day TTL."""

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger
from apps.journal.services import JournalService
from apps.notes.services import NoteService
from apps.tasks.models import Task
from apps.tasks.services import TaskService

from .models import OfflineSyncReceipt


MAX_BATCH_SIZE = 25
OFFLINE_RECEIPT_TTL_DAYS = 30
ALLOWED_ACTIONS = ('NOTE_CREATE', 'JOURNAL_CREATE', 'TASK_COMPLETE')


def _parse_utc_datetime(raw_value):
    if not raw_value or not isinstance(raw_value, str):
        return None
    dt = parse_datetime(raw_value.strip())
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, ZoneInfo('UTC'))
    return dt.astimezone(ZoneInfo('UTC'))


class PWAService:
    """Processes offline-queued client mutations idempotently per authenticated user."""

    @classmethod
    def purge_expired_receipts(cls, user=None, reference_now=None):
        now = reference_now or timezone.now()
        qs = OfflineSyncReceipt.objects.filter(expires_at__lte=now)
        if user is not None:
            qs = qs.filter(user=user)
        deleted_count, _ = qs.delete()
        return deleted_count

    @classmethod
    def _parse_uuid_v4(cls, raw_val, label='client_mutation_id'):
        if not raw_val or not isinstance(raw_val, str):
            raise ValidationError(_("Missing %(label)s.") % {'label': label})
        try:
            parsed = uuid.UUID(raw_val.strip())
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValidationError(_("Invalid UUID for %(label)s.") % {'label': label}) from exc
        if parsed.version != 4:
            raise ValidationError(_("%(label)s must be a valid UUIDv4.") % {'label': label})
        return parsed

    @classmethod
    def process_sync_batch(cls, user, items, reference_now=None):
        if not isinstance(items, list):
            raise ValidationError(_("'items' must be a list of offline mutations."))
        if len(items) > MAX_BATCH_SIZE:
            raise ValidationError(
                _("Offline sync batch cannot exceed %(limit)s mutations.") % {'limit': MAX_BATCH_SIZE}
            )

        now = reference_now or timezone.now()
        cls.purge_expired_receipts(user=user, reference_now=now)
        expires_at = now + timedelta(days=OFFLINE_RECEIPT_TTL_DAYS)

        results = []
        applied_count = 0

        for entry in items:
            if not isinstance(entry, dict):
                results.append({'status': 'error', 'reason': 'Mutation entry must be a JSON object.'})
                continue

            raw_id = entry.get('client_mutation_id')
            try:
                mut_uuid = cls._parse_uuid_v4(raw_id, 'client_mutation_id')
            except ValidationError as exc:
                results.append({'client_mutation_id': raw_id, 'status': 'error', 'reason': exc.messages[0]})
                continue

            # Idempotency check before executing any mutation
            existing = OfflineSyncReceipt.objects.filter(
                user=user, client_mutation_id=mut_uuid, expires_at__gt=now
            ).first()
            if existing:
                results.append({
                    'client_mutation_id': str(mut_uuid),
                    'status': 'duplicate_ignored',
                    'receipt_status': existing.status,
                    'target_id': str(existing.target_id) if existing.target_id else None,
                    'reason': existing.detail_message,
                })
                continue

            # Enforce 30-day client queue retention cutoff
            queued_at = _parse_utc_datetime(entry.get('queued_at'))
            if queued_at and (now - queued_at) > timedelta(days=OFFLINE_RECEIPT_TTL_DAYS):
                results.append({
                    'client_mutation_id': str(mut_uuid),
                    'status': 'expired',
                    'reason': 'Queued mutation exceeded 30-day offline retention window.',
                })
                continue

            action_type = entry.get('action_type')
            if action_type not in ALLOWED_ACTIONS:
                results.append({
                    'client_mutation_id': str(mut_uuid),
                    'status': 'error',
                    'reason': f"Unsupported offline action: {action_type}",
                })
                continue

            payload = entry.get('payload') if isinstance(entry.get('payload'), dict) else {}
            result = cls._apply_single_mutation(
                user=user,
                mut_uuid=mut_uuid,
                action_type=action_type,
                payload=payload,
                expires_at=expires_at,
            )
            if result['status'] == 'applied':
                applied_count += 1
            results.append(result)

        if applied_count > 0:
            ActivityLogger.log(
                user=user,
                action='UPDATE',
                module_name='PWA',
                record_id=user.pk,
                record_title='Offline Queue Sync',
                changes={'applied_mutations': applied_count, 'batch_size': len(items)},
            )

        return {'ok': True, 'applied_count': applied_count, 'results': results}

    @classmethod
    def _apply_single_mutation(cls, user, mut_uuid, action_type, payload, expires_at):
        try:
            with transaction.atomic():
                if action_type == 'NOTE_CREATE':
                    note = NoteService.create_note(
                        user=user,
                        title=(payload.get('title') or '').strip(),
                        content=(payload.get('content') or '').strip(),
                    )
                    receipt = OfflineSyncReceipt.objects.create(
                        user=user,
                        client_mutation_id=mut_uuid,
                        action_type=action_type,
                        target_id=note.pk,
                        status='APPLIED',
                        detail_message='Note synced',
                        expires_at=expires_at,
                    )
                    return {
                        'client_mutation_id': str(mut_uuid),
                        'status': 'applied',
                        'receipt_status': receipt.status,
                        'target_id': str(note.pk),
                    }

                if action_type == 'JOURNAL_CREATE':
                    entry_date = None
                    if isinstance(payload.get('entry_date'), str):
                        entry_date = parse_date(payload['entry_date'].strip())
                    je = JournalService.create_entry(
                        user=user,
                        entry_date=entry_date,
                        title=(payload.get('title') or '').strip(),
                        thoughts=(payload.get('thoughts') or '').strip(),
                        experiences=(payload.get('experiences') or '').strip(),
                        achievements=(payload.get('achievements') or '').strip(),
                        mistakes=(payload.get('mistakes') or '').strip(),
                        reflections=(payload.get('reflections') or '').strip(),
                    )
                    receipt = OfflineSyncReceipt.objects.create(
                        user=user,
                        client_mutation_id=mut_uuid,
                        action_type=action_type,
                        target_id=je.pk,
                        status='APPLIED',
                        detail_message='Journal entry synced',
                        expires_at=expires_at,
                    )
                    return {
                        'client_mutation_id': str(mut_uuid),
                        'status': 'applied',
                        'receipt_status': receipt.status,
                        'target_id': str(je.pk),
                    }

                # TASK_COMPLETE
                raw_target = payload.get('target_id')
                try:
                    target_uuid = uuid.UUID(str(raw_target).strip())
                except (ValueError, AttributeError, TypeError):
                    return {
                        'client_mutation_id': str(mut_uuid),
                        'status': 'error',
                        'reason': 'Invalid task target_id.',
                    }

                task = Task.objects.filter(pk=target_uuid, user=user, is_deleted=False).first()
                if not task:
                    receipt = OfflineSyncReceipt.objects.create(
                        user=user,
                        client_mutation_id=mut_uuid,
                        action_type=action_type,
                        target_id=target_uuid,
                        status='CONFLICT',
                        detail_message='Task not found or deleted.',
                        expires_at=expires_at,
                    )
                    return {
                        'client_mutation_id': str(mut_uuid),
                        'status': 'conflict',
                        'receipt_status': receipt.status,
                        'target_id': str(target_uuid),
                        'reason': receipt.detail_message,
                    }

                expected_updated = _parse_utc_datetime(payload.get('expected_updated_at'))
                if expected_updated and task.updated_at > expected_updated + timedelta(seconds=1):
                    receipt = OfflineSyncReceipt.objects.create(
                        user=user,
                        client_mutation_id=mut_uuid,
                        action_type=action_type,
                        target_id=task.pk,
                        status='CONFLICT',
                        detail_message='Task was updated on server before offline sync arrived.',
                        expires_at=expires_at,
                    )
                    return {
                        'client_mutation_id': str(mut_uuid),
                        'status': 'conflict',
                        'receipt_status': receipt.status,
                        'target_id': str(task.pk),
                        'reason': receipt.detail_message,
                    }

                TaskService.complete_task(user, task, allow_with_unfinished_prereqs=False)
                receipt = OfflineSyncReceipt.objects.create(
                    user=user,
                    client_mutation_id=mut_uuid,
                    action_type=action_type,
                    target_id=task.pk,
                    status='APPLIED',
                    detail_message='Task marked completed',
                    expires_at=expires_at,
                )
                return {
                    'client_mutation_id': str(mut_uuid),
                    'status': 'applied',
                    'receipt_status': receipt.status,
                    'target_id': str(task.pk),
                }
        except IntegrityError:
            return {
                'client_mutation_id': str(mut_uuid),
                'status': 'duplicate_ignored',
                'reason': 'Concurrent duplicate mutation ignored.',
            }
        except ValidationError as exc:
            msg = exc.messages[0] if getattr(exc, 'messages', None) else str(exc)
            if action_type == 'TASK_COMPLETE':
                OfflineSyncReceipt.objects.get_or_create(
                    user=user,
                    client_mutation_id=mut_uuid,
                    defaults={
                        'action_type': action_type,
                        'status': 'CONFLICT',
                        'detail_message': msg[:250],
                        'expires_at': expires_at,
                    },
                )
                return {
                    'client_mutation_id': str(mut_uuid),
                    'status': 'conflict',
                    'reason': msg,
                }
            return {
                'client_mutation_id': str(mut_uuid),
                'status': 'error',
                'reason': msg,
            }
