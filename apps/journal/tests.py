import json
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from apps.common.models import ActivityLog, RecycleBinItem
from apps.common.services import search_registry

from .models import JournalEntry
from .services import JournalService

User = get_user_model()


class JournalModuleTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username='journal_a',
            email='journal_a@example.com',
            password='Password123!',
            first_name='Journal',
            last_name='Owner',
        )
        self.user_a.settings.timezone = 'Asia/Kolkata'
        self.user_a.settings.save()

        self.user_b = User.objects.create_user(
            username='journal_b',
            email='journal_b@example.com',
            password='Password123!',
            first_name='Other',
            last_name='Journaler',
        )

        self.client = Client()
        self.client.force_login(self.user_a)

    def test_multiple_entries_same_date_and_empty_validation(self):
        d = date(2026, 11, 26)
        e1 = JournalService.create_entry(
            user=self.user_a,
            entry_date=d,
            title='Morning Intention',
            thoughts='Focused on clean Phase 7 architecture.',
            achievements='Verified Phase 6 pause-stop invariant.',
        )
        e2 = JournalService.create_entry(
            user=self.user_a,
            entry_date=d,
            title='Evening Debrief',
            experiences='Shipped Notes & Daily Journal separately.',
            mistakes='Nearly forgot M2M search distinctness.',
            reflections='Checking details early prevents subtle bugs.',
        )
        self.assertEqual(JournalEntry.objects.filter(user=self.user_a, date=d).count(), 2)
        self.assertEqual(e1.date, e2.date)

        # Reject completely empty entry across all 5 reflection fields
        with self.assertRaises(ValidationError):
            JournalService.create_entry(user=self.user_a, entry_date=d, title='Empty body')

    def test_preserve_creation_timestamp_across_edits_and_date_filters(self):
        d1 = date(2026, 11, 20)
        d2 = date(2026, 11, 26)
        e1 = JournalService.create_entry(
            user=self.user_a,
            entry_date=d1,
            thoughts='Deep thought on learning Django signals.',
            mistakes='Rushed initial test fixture.',
        )
        e2 = JournalService.create_entry(
            user=self.user_a,
            entry_date=d2,
            achievements='Completed 10k walking goal cleanly.',
        )
        created_orig = e1.created_at

        JournalService.update_entry(
            user=self.user_a,
            entry=e1,
            reflections='Added post-review takeaway.',
        )
        e1.refresh_from_db()
        self.assertEqual(e1.created_at, created_orig)
        self.assertGreaterEqual(e1.updated_at, created_orig)

        # Filter by search text, section, and date range in views
        res_q = self.client.get(reverse('journal:list'), {'q': 'Django signals'})
        self.assertEqual(res_q.status_code, 200)
        self.assertContains(res_q, 'Nov 20, 2026')
        self.assertNotContains(res_q, '10k walking goal')

        res_sec = self.client.get(reverse('journal:list'), {'section': 'mistakes'})
        self.assertContains(res_sec, 'Nov 20, 2026')
        self.assertNotContains(res_sec, '10k walking goal')

        res_by_date = self.client.get(reverse('journal:list'), {'tab': 'by-date', 'date': d1.isoformat()})
        self.assertEqual(res_by_date.status_code, 200)
        self.assertContains(res_by_date, 'Deep thought on learning Django signals.')
        self.assertNotContains(res_by_date, '10k walking goal')

    def test_activity_log_never_exposes_private_journal_content(self):
        secret_thoughts = 'SECRET_THOUGHTS_901'
        secret_exp = 'SECRET_EXPERIENCES_902'
        secret_ach = 'SECRET_ACHIEVEMENTS_903'
        secret_mis = 'SECRET_MISTAKES_904'
        secret_ref = 'SECRET_REFLECTIONS_905'
        secret_title = 'SECRET_PRIVATE_HEADING_906'

        entry = JournalService.create_entry(
            user=self.user_a,
            entry_date=date(2026, 11, 26),
            title=secret_title,
            thoughts=secret_thoughts,
            experiences=secret_exp,
            achievements=secret_ach,
            mistakes=secret_mis,
            reflections=secret_ref,
        )
        JournalService.update_entry(
            user=self.user_a,
            entry=entry,
            reflections=secret_ref + '_EDITED',
        )
        bin_item = JournalService.delete_entry(self.user_a, entry)
        JournalService.restore_entry(self.user_a, bin_item)

        logs = ActivityLog.objects.filter(user=self.user_a, module_name='journal')
        self.assertGreaterEqual(logs.count(), 4)
        for log in logs:
            combined = f"{log.record_title} {json.dumps(log.changes)}"
            for secret in [secret_thoughts, secret_exp, secret_ach, secret_mis, secret_ref, secret_title]:
                self.assertNotIn(secret, combined)
            if log.action in ('CREATE', 'UPDATE'):
                self.assertIn('[PRIVATE_CONTENT_OMITTED', log.changes.get('thoughts', ''))
                self.assertIn('[PRIVATE_CONTENT_OMITTED', log.changes.get('reflections', ''))

        # RecycleBinItem title also stays privacy-safe
        self.assertNotIn(secret_title, RecycleBinItem.objects.filter(user=self.user_a).first().record_title if RecycleBinItem.objects.filter(user=self.user_a).exists() else '')

    def test_recycle_bin_global_search_and_cross_user_isolation(self):
        entry_a = JournalService.create_entry(
            user=self.user_a,
            entry_date=date(2026, 11, 26),
            title='Confidential Mirror Entry',
            thoughts='User A inner reflections keyword_zeta.',
        )
        entry_b = JournalService.create_entry(
            user=self.user_b,
            entry_date=date(2026, 11, 26),
            title='Other User Mirror Entry',
            thoughts='User B reflections keyword_zeta.',
        )

        # Global search strictly isolates per user
        hits_a = search_registry.search(self.user_a, 'keyword_zeta')
        self.assertEqual([h['title'] for h in hits_a if h['module'] == 'journal'], ['Confidential Mirror Entry'])
        hits_b = search_registry.search(self.user_b, 'keyword_zeta')
        self.assertEqual([h['title'] for h in hits_b if h['module'] == 'journal'], ['Other User Mirror Entry'])

        # Soft delete removes from views and global search, restore brings it back
        bin_item = JournalService.delete_entry(self.user_a, entry_a)
        self.assertEqual(len([h for h in search_registry.search(self.user_a, 'keyword_zeta') if h['module'] == 'journal']), 0)
        JournalService.restore_entry(self.user_a, bin_item)
        entry_a.refresh_from_db()
        self.assertFalse(entry_a.is_deleted)

        # Cross-user service and HTTP isolation
        with self.assertRaises(PermissionError):
            JournalService.update_entry(self.user_b, entry_a, thoughts='Tamper')
        with self.assertRaises(PermissionError):
            JournalService.delete_entry(self.user_b, entry_a)

        self.client.force_login(self.user_b)
        self.assertEqual(self.client.get(reverse('journal:detail', args=[entry_a.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('journal:edit', args=[entry_a.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('journal:delete', args=[entry_a.pk])).status_code, 404)

    def test_journal_http_crud_and_by_date_views_e2e(self):
        # Create entry via POST
        create_resp = self.client.post(reverse('journal:create'), {
            'date': '2026-11-26',
            'title': 'Evening Review',
            'thoughts': 'Reflecting on architecture separation.',
            'experiences': 'Built clean Phase 7 UI.',
            'achievements': 'Zero regressions in 189+ existing tests.',
            'mistakes': '',
            'reflections': 'Test early, test often.',
        })
        created = JournalEntry.objects.get(user=self.user_a, date=date(2026, 11, 26), title='Evening Review')
        self.assertRedirects(create_resp, reverse('journal:detail', args=[created.pk]))

        # Detail view shows filled sections
        det = self.client.get(reverse('journal:detail', args=[created.pk]))
        self.assertContains(det, 'Reflecting on architecture separation.')
        self.assertContains(det, 'Zero regressions in 189+ existing tests.')

        # Edit via POST preserves created_at and updates fields
        orig_created = created.created_at
        edit_resp = self.client.post(reverse('journal:edit', args=[created.pk]), {
            'date': '2026-11-26',
            'title': 'Evening Review Updated',
            'thoughts': 'Reflecting on architecture separation.',
            'experiences': 'Built clean Phase 7 UI.',
            'achievements': 'Zero regressions in 189+ existing tests.',
            'mistakes': 'Forgot initial commit check note.',
            'reflections': 'Test early, test often.',
        })
        self.assertRedirects(edit_resp, reverse('journal:detail', args=[created.pk]))
        created.refresh_from_db()
        self.assertEqual(created.created_at, orig_created)
        self.assertEqual(created.mistakes, 'Forgot initial commit check note.')

        # Delete via POST -> RecycleBin
        del_resp = self.client.post(reverse('journal:delete', args=[created.pk]))
        self.assertRedirects(del_resp, f"{reverse('journal:list')}?date=2026-11-26")
        created.refresh_from_db()
        self.assertTrue(created.is_deleted)
        self.assertTrue(
            RecycleBinItem.objects.filter(user=self.user_a, record_id=created.pk, module_name='journal').exists()
        )

    def test_unified_journal_workspace_tabs_redirects_and_isolation(self):
        from urllib.parse import parse_qs, urlparse

        d1 = date(2026, 11, 20)
        JournalService.create_entry(
            user=self.user_a,
            entry_date=d1,
            title='Alpha Daily Entry',
            thoughts='Focused on deep architecture.',
        )
        JournalService.create_entry(
            user=self.user_b,
            entry_date=d1,
            title='Secret UserB Entry',
            thoughts='Confidential B reflection.',
        )

        for tab in ('today', 'by-date', 'by_date', 'unknown'):
            params = {'tab': tab}
            if 'date' in tab:
                params['date'] = d1.isoformat()
            resp = self.client.get(reverse('journal:list'), params)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'class="workspace-tabs"')
            self.assertContains(resp, 'Alpha Daily Entry')
            self.assertNotContains(resp, 'Secret UserB Entry')

        redir = self.client.get(reverse('journal:by_date'), {'date': d1.isoformat()})
        self.assertEqual(redir.status_code, 302)
        parsed = urlparse(redir['Location'])
        self.assertEqual(parsed.path, reverse('journal:list'))
        qs = parse_qs(parsed.query)
        self.assertEqual(qs.get('tab'), ['by-date'])
        self.assertEqual(qs.get('date'), [d1.isoformat()])
        self.assertEqual(
            self.client.get(reverse('journal:by_date'), {'date': d1.isoformat()}, follow=True).status_code,
            200,
        )

        self.client.force_login(self.user_b)
        for tab in ('today', 'by-date'):
            other_resp = self.client.get(reverse('journal:list'), {'tab': tab, 'date': d1.isoformat()})
            self.assertEqual(other_resp.status_code, 200)
            self.assertNotContains(other_resp, 'Alpha Daily Entry')
            self.assertNotContains(other_resp, 'Focused on deep architecture.')
