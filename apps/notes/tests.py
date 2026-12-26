import json

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from apps.common.models import ActivityLog, RecycleBinItem, Tag
from apps.common.services import RecycleBinService, search_registry

from .models import Note, NoteCategory, NoteRevision
from .services import NoteService

User = get_user_model()


class NotesModuleTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username='notes_a',
            email='notes_a@example.com',
            password='Password123!',
            first_name='Note',
            last_name='Owner',
        )
        self.user_b = User.objects.create_user(
            username='notes_b',
            email='notes_b@example.com',
            password='Password123!',
            first_name='Other',
            last_name='User',
        )
        self.cat_work = NoteService.create_category(
            self.user_a, name='Architecture', description='System notes', color='#2563eb', icon='layers'
        )
        self.cat_personal = NoteService.create_category(
            self.user_a, name='Reading', color='#10b981'
        )
        self.tag_django = NoteService.create_tag(self.user_a, name='django', color='#059669')
        self.tag_b = NoteService.create_tag(self.user_b, name='secret-b-tag')

        self.client = Client()
        self.client.force_login(self.user_a)

    def test_note_creation_validation_pinning_and_tags(self):
        note = NoteService.create_note(
            user=self.user_a,
            title='Eventual Consistency Notes',
            content='Use select_for_update and snapshots for reliable state.',
            category=self.cat_work,
            tags=[self.tag_django],
            new_tag_names='architecture, patterns',
            is_pinned=True,
        )
        self.assertTrue(note.is_pinned)
        self.assertIsNotNone(note.pinned_at)
        self.assertEqual(note.effective_category_name, 'Architecture')
        self.assertEqual(set(note.tags.values_list('name', flat=True)), {'django', 'architecture', 'patterns'})
        self.assertEqual(note.revisions.count(), 1)
        self.assertEqual(note.revisions.first().revision_number, 1)

        # Empty title or content rejected
        with self.assertRaises(ValidationError):
            NoteService.create_note(self.user_a, title='   ', content='Valid content')
        with self.assertRaises(ValidationError):
            NoteService.create_note(self.user_a, title='Valid title', content='   ')

        # Duplicate NoteCategory for same user rejected, allowed for other user
        with self.assertRaises(ValidationError):
            NoteService.create_category(self.user_a, name='architecture')
        other_cat = NoteService.create_category(self.user_b, name='Architecture')
        self.assertEqual(other_cat.name, 'Architecture')

    def test_revision_history_and_restore_version(self):
        note = NoteService.create_note(
            user=self.user_a,
            title='Draft v1',
            content='Initial body content v1.',
            category=self.cat_work,
        )
        original_created = note.created_at

        NoteService.update_note(
            user=self.user_a,
            note=note,
            title='Draft v2',
            content='Revised body content v2.',
        )
        self.assertEqual(note.revisions.count(), 2)
        rev1 = note.revisions.get(revision_number=1)

        # Toggling pin alone must NOT create redundant content revision
        NoteService.toggle_pin(self.user_a, note)
        self.assertTrue(note.is_pinned)
        self.assertEqual(note.revisions.count(), 2)

        # Restore v1 cleanly
        NoteService.restore_revision(self.user_a, note, rev1)
        note.refresh_from_db()
        self.assertEqual(note.title, 'Draft v1')
        self.assertEqual(note.content, 'Initial body content v1.')
        self.assertEqual(note.created_at, original_created)
        self.assertEqual(note.revisions.count(), 3)

    def test_safe_category_deletion_preserves_notes_and_snapshots(self):
        n1 = NoteService.create_note(self.user_a, title='Keep Note 1', content='Body 1', category=self.cat_work)
        n2 = NoteService.create_note(self.user_a, title='Keep Note 2', content='Body 2', category=self.cat_work)

        # Delete category without reassignment -> SET_NULL + snapshots preserved
        NoteService.delete_category(self.user_a, self.cat_work)
        n1.refresh_from_db()
        n2.refresh_from_db()
        self.assertFalse(n1.is_deleted)
        self.assertIsNone(n1.category)
        self.assertEqual(n1.effective_category_name, 'Architecture')
        self.assertEqual(n1.effective_category_color, '#2563eb')

        # Reassignment works cleanly too
        NoteService.update_note(self.user_a, n2, category=self.cat_personal)
        cat_extra = NoteService.create_category(self.user_a, name='Temp Cat')
        NoteService.update_note(self.user_a, n1, category=cat_extra)
        NoteService.delete_category(self.user_a, cat_extra, reassign_to=self.cat_personal)
        n1.refresh_from_db()
        self.assertEqual(n1.category, self.cat_personal)
        self.assertEqual(n1.effective_category_name, 'Reading')

    def test_notes_search_filters_sorting_and_global_search_distinct(self):
        unpinned = NoteService.create_note(
            self.user_a, title='Alpha Unpinned', content='PostgreSQL tuning checklist',
            category=self.cat_work, new_tag_names='db, db-perf', is_pinned=False,
        )
        pinned = NoteService.create_note(
            self.user_a, title='Zeta Pinned Note', content='SQL indexing guide',
            category=self.cat_personal, tags=[self.tag_django], new_tag_names='db', is_pinned=True,
        )
        other_note = NoteService.create_note(
            self.user_b, title='User B PostgreSQL Note', content='Foreign confidential note content'
        )

        # Search list view + pinned-first ordering
        res = self.client.get(reverse('notes:list'), {'q': 'db'})
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Zeta Pinned Note')
        self.assertContains(res, 'Alpha Unpinned')
        self.assertNotContains(res, 'User B PostgreSQL Note')
        content = res.content.decode()
        self.assertLess(content.index('Zeta Pinned Note'), content.index('Alpha Unpinned'))

        # Filter by pinned only
        pinned_res = self.client.get(reverse('notes:list'), {'pinned': 'pinned'})
        self.assertContains(pinned_res, 'Zeta Pinned Note')
        self.assertNotContains(pinned_res, 'Alpha Unpinned')

        # Global SearchRegistry: matching via tag name returns distinct single match scoped strictly to owner
        gs_a = search_registry.search(self.user_a, 'db')
        note_hits = [r for r in gs_a if r['module'] == 'notes']
        self.assertEqual(len({r['url'] for r in note_hits}), len(note_hits))
        self.assertTrue(any('Alpha Unpinned' in r['title'] for r in note_hits))

        gs_b = search_registry.search(self.user_b, 'PostgreSQL')
        self.assertEqual([r['title'] for r in gs_b if r['module'] == 'notes'], ['User B PostgreSQL Note'])

    def test_recycle_bin_and_activity_log_privacy_protection(self):
        secret_text = 'SUPER_PRIVATE_NOTE_CONTENT_88321'
        note = NoteService.create_note(
            self.user_a,
            title='Private Roadmap',
            content=secret_text,
            category=self.cat_work,
            tags=[self.tag_django],
        )
        updated_secret = 'UPDATED_SECRET_NOTE_TEXT_99412'
        NoteService.update_note(self.user_a, note, content=updated_secret)
        bin_item = NoteService.delete_note(self.user_a, note)
        self.assertEqual(bin_item.module_name, 'notes')
        self.assertEqual(Note.objects.filter(user=self.user_a).count(), 0)

        # Delete category & tag while note is in Recycle Bin; restoring note stays resilient
        NoteService.delete_category(self.user_a, self.cat_work)
        NoteService.delete_tag(self.user_a, self.tag_django)
        NoteService.restore_note(self.user_a, bin_item)
        note.refresh_from_db()
        self.assertFalse(note.is_deleted)
        self.assertEqual(note.effective_category_name, 'Architecture')
        self.assertEqual(list(note.active_tags), [])

        # Private note text must NEVER appear in ActivityLog
        logs = ActivityLog.objects.filter(user=self.user_a, module_name='notes')
        self.assertGreaterEqual(logs.count(), 4)
        for log in logs:
            serialized = json.dumps(log.changes)
            self.assertNotIn(secret_text, serialized)
            self.assertNotIn(updated_secret, serialized)
            if 'content' in log.changes:
                self.assertIn('[PRIVATE_CONTENT_OMITTED', log.changes['content'])

    def test_cross_user_isolation_and_views(self):
        note_a = NoteService.create_note(
            self.user_a, title='Owner Secret Note', content='Confidential Owner Text', category=self.cat_work
        )
        rev_a = note_a.revisions.first()

        # Service layer rejects foreign access
        with self.assertRaises(PermissionError):
            NoteService.create_note(self.user_b, title='Hack', content='Body', category=self.cat_work)
        with self.assertRaises(PermissionError):
            NoteService.create_note(self.user_b, title='HackTag', content='Body', tags=[self.tag_django])
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                # M2M signal directly blocks cross-user tag attachment
                note_a.tags.add(self.tag_b)
        with self.assertRaises(PermissionError):
            NoteService.update_note(self.user_b, note_a, title='Hijack')
        with self.assertRaises(PermissionError):
            NoteService.toggle_pin(self.user_b, note_a)
        with self.assertRaises(PermissionError):
            NoteService.delete_note(self.user_b, note_a)
        with self.assertRaises(PermissionError):
            NoteService.restore_revision(self.user_b, note_a, rev_a)
        with self.assertRaises(PermissionError):
            NoteService.delete_category(self.user_b, self.cat_work)
        with self.assertRaises(PermissionError):
            NoteService.delete_tag(self.user_b, self.tag_django)

        # HTTP views return 404 to User B
        self.client.force_login(self.user_b)
        for url in [
            reverse('notes:detail', args=[note_a.pk]),
            reverse('notes:edit', args=[note_a.pk]),
            reverse('notes:category_detail', args=[self.cat_work.pk]),
            reverse('notes:category_edit', args=[self.cat_work.pk]),
            reverse('notes:category_delete', args=[self.cat_work.pk]),
        ]:
            self.assertEqual(self.client.get(url).status_code, 404)
        for post_url in [
            reverse('notes:toggle_pin', args=[note_a.pk]),
            reverse('notes:delete', args=[note_a.pk]),
            reverse('notes:restore_revision', args=[note_a.pk, rev_a.pk]),
            reverse('notes:tag_delete', args=[self.tag_django.pk]),
        ]:
            self.assertEqual(self.client.post(post_url).status_code, 404)

    def test_notes_categories_and_tags_http_crud_e2e(self):
        # Create category via POST -> redirects into unified categories tab
        cat_resp = self.client.post(reverse('notes:category_create'), {
            'name': 'Deep Guides',
            'description': 'Technical guides',
            'color': '#0ea5e9',
            'icon': 'book',
        })
        self.assertRedirects(cat_resp, f"{reverse('notes:list')}?tab=categories")
        new_cat = NoteCategory.objects.get(user=self.user_a, name='Deep Guides')

        # Create tag via POST
        tag_resp = self.client.post(reverse('notes:tags'), {
            'name': 'security',
            'color': '#ef4444',
        })
        self.assertRedirects(tag_resp, reverse('notes:tags'))
        new_tag = Tag.objects.get(user=self.user_a, name='security')

        # Create Note via POST
        create_resp = self.client.post(reverse('notes:create'), {
            'title': 'HTTP End-to-End Note',
            'content': 'Body created through NoteForm view.',
            'category': str(new_cat.pk),
            'tags': [str(new_tag.pk)],
            'new_tags': 'inline-tag',
            'is_pinned': 'on',
        })
        created_note = Note.objects.get(user=self.user_a, title='HTTP End-to-End Note')
        self.assertRedirects(create_resp, reverse('notes:detail', args=[created_note.pk]))
        self.assertTrue(created_note.is_pinned)

        # Edit Note via POST
        edit_resp = self.client.post(reverse('notes:edit', args=[created_note.pk]), {
            'title': 'HTTP Updated Note',
            'content': 'Edited body content.',
            'category': str(new_cat.pk),
            'tags': [str(new_tag.pk)],
            'new_tags': '',
        })
        self.assertRedirects(edit_resp, reverse('notes:detail', args=[created_note.pk]))
        created_note.refresh_from_db()
        self.assertEqual(created_note.title, 'HTTP Updated Note')
        self.assertEqual(created_note.revisions.count(), 2)

        # Delete Category safely via POST without deleting Note
        # First verify editing category via POST updates note snapshots and redirects to categories tab
        cat_edit_resp = self.client.post(reverse('notes:category_edit', args=[new_cat.pk]), {
            'name': 'Deep Guides Renamed',
            'description': 'Technical guides',
            'color': '#0284c7',
            'icon': 'book',
        })
        self.assertRedirects(cat_edit_resp, f"{reverse('notes:list')}?tab=categories")
        created_note.refresh_from_db()
        self.assertEqual(created_note.category_name_snapshot, 'Deep Guides Renamed')

        del_cat_resp = self.client.post(reverse('notes:category_delete', args=[new_cat.pk]), {})
        self.assertRedirects(del_cat_resp, f"{reverse('notes:list')}?tab=categories")
        created_note.refresh_from_db()
        self.assertFalse(created_note.is_deleted)
        self.assertEqual(created_note.effective_category_name, 'Deep Guides Renamed')

        # Soft delete Note via POST -> RecycleBin
        del_note_resp = self.client.post(reverse('notes:delete', args=[created_note.pk]))
        self.assertRedirects(del_note_resp, reverse('notes:list'))
        created_note.refresh_from_db()
        self.assertTrue(created_note.is_deleted)

    def test_unified_notes_workspace_tabs_redirects_and_isolation(self):
        from urllib.parse import parse_qs, urlparse

        note_a = NoteService.create_note(
            self.user_a, title='Alpha System Notes', content='Distributed systems patterns', category=self.cat_work
        )
        cat_b = NoteService.create_category(self.user_b, name='Secret Category B')
        NoteService.create_note(self.user_b, title='Secret Note B', content='Confidential B content', category=cat_b)

        for tab in ('list', 'categories', 'unknown_fallback'):
            resp = self.client.get(reverse('notes:list'), {'tab': tab})
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'class="workspace-tabs"')
            self.assertNotContains(resp, 'Secret Note B')
            self.assertNotContains(resp, 'Secret Category B')

        self.assertContains(self.client.get(reverse('notes:list'), {'tab': 'list'}), note_a.title)
        self.assertContains(self.client.get(reverse('notes:list'), {'tab': 'categories'}), self.cat_work.name)

        redir = self.client.get(reverse('notes:categories'), {'q': 'arch'})
        self.assertEqual(redir.status_code, 302)
        parsed = urlparse(redir['Location'])
        self.assertEqual(parsed.path, reverse('notes:list'))
        qs = parse_qs(parsed.query)
        self.assertEqual(qs.get('tab'), ['categories'])
        self.assertEqual(qs.get('q'), ['arch'])
        self.assertEqual(self.client.get(reverse('notes:categories'), {'q': 'arch'}, follow=True).status_code, 200)

        self.client.force_login(self.user_b)
        for tab in ('list', 'categories'):
            other_ws = self.client.get(reverse('notes:list'), {'tab': tab})
            self.assertEqual(other_ws.status_code, 200)
            self.assertNotContains(other_ws, note_a.title)
            self.assertNotContains(other_ws, self.cat_work.name)
