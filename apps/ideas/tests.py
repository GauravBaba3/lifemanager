import json

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.common.models import ActivityLog, RecycleBinItem, Tag
from apps.common.services import RecycleBinService, search_registry
from apps.goals.models import Goal
from apps.goals.services import GoalService
from apps.notes.models import Note
from apps.notes.services import NoteService
from apps.tasks.models import Task
from apps.tasks.services import TaskService

from .models import (
    Idea,
    IdeaCategory,
    IdeaGoalLink,
    IdeaNoteLink,
    IdeaStatusHistory,
    IdeaTaskLink,
)
from .services import IdeaService

User = get_user_model()


def _make_user(username, email):
    return User.objects.create_user(
        username=username,
        email=email,
        password='Password123!',
        first_name='Idea',
        last_name='User',
    )


class IdeaWorkflowAndCategoryTests(TestCase):
    def setUp(self):
        self.user = _make_user('idea_u1', 'idea_u1@example.com')
        self.other = _make_user('idea_u2', 'idea_u2@example.com')

    def test_category_crud_and_safe_deletion_preserves_ideas(self):
        prod = IdeaService.create_category(self.user, 'Product Concepts', color='#3B82F6')
        arch = IdeaService.create_category(self.user, 'Architecture', color='#8B5CF6')

        with self.assertRaises(ValidationError):
            IdeaService.create_category(self.user, 'product concepts')

        idea1 = IdeaService.create_idea(
            self.user, 'Offline Sync Cache', 'Use IndexedDB queue cleanly.', category=prod
        )
        idea2 = IdeaService.create_idea(
            self.user, 'Modular Search Index', 'Unify per-module indexes.', category=arch
        )

        # Update category syncs live snapshot
        IdeaService.update_category(self.user, prod, name='Product Bets', color='#2563EB')
        idea1.refresh_from_db()
        self.assertEqual(idea1.category_name_snapshot, 'Product Bets')

        # Reassign arch -> prod cleanly
        IdeaService.delete_category(self.user, arch, reassign_to=prod)
        idea2.refresh_from_db()
        self.assertEqual(idea2.category, prod)
        self.assertEqual(idea2.effective_category_name, 'Product Bets')

        # Delete prod without reassignment sets category=None while retaining snapshots
        IdeaService.delete_category(self.user, prod)
        idea1.refresh_from_db()
        self.assertFalse(idea1.is_deleted)
        self.assertIsNone(idea1.category)
        self.assertEqual(idea1.category_name_snapshot, 'Product Bets')
        self.assertEqual(idea1.effective_category_name, 'Product Bets')

    def test_pipeline_state_machine_validation_and_history_preservation(self):
        # Empty title / description / starting directly in terminal status rejected
        with self.assertRaises(ValidationError):
            IdeaService.create_idea(self.user, '  ', 'Desc')
        with self.assertRaises(ValidationError):
            IdeaService.create_idea(self.user, 'Valid', '  ')
        with self.assertRaises(ValidationError):
            IdeaService.create_idea(self.user, 'Direct Ship', 'Skipped workflow', status='IMPLEMENTED')

        idea = IdeaService.create_idea(
            self.user,
            'Automated Test Runner UI',
            'Surface per-module pass metrics inside dev toolbar.',
            priority='HIGH',
            new_tag_names='devex, testing',
        )
        self.assertEqual(idea.status, 'NEW')
        self.assertEqual(idea.status_history.count(), 1)
        self.assertEqual(set(idea.tags.values_list('name', flat=True)), {'devex', 'testing'})

        # Disallow direct NEW -> IMPLEMENTED jump
        with self.assertRaises(ValidationError):
            IdeaService.transition_status(self.user, idea, 'IMPLEMENTED')

        # Valid workflow progression: NEW -> EXPLORING -> IN_PROGRESS -> IMPLEMENTED
        IdeaService.transition_status(self.user, idea, 'EXPLORING', rationale='Benchmarked overhead < 5ms')
        IdeaService.transition_status(self.user, idea, 'IN_PROGRESS', rationale='Assigned implementation sprint')
        IdeaService.transition_status(self.user, idea, 'IMPLEMENTED', rationale='Shipped to master')
        idea.refresh_from_db()
        self.assertEqual(idea.status, 'IMPLEMENTED')
        self.assertIsNotNone(idea.implemented_at)
        self.assertIsNone(idea.rejected_at)

        # Reopen back to IN_PROGRESS, then test REJECTED guard
        IdeaService.transition_status(self.user, idea, 'IN_PROGRESS', rationale='Adding dark mode tweaks')
        idea.refresh_from_db()
        self.assertIsNone(idea.implemented_at)

        IdeaService.transition_status(self.user, idea, 'REJECTED', rationale='Scope deferred indefinitely')
        idea.refresh_from_db()
        self.assertEqual(idea.status, 'REJECTED')
        self.assertIsNotNone(idea.rejected_at)

        # Cannot jump straight from REJECTED -> IMPLEMENTED without reopening to NEW/EXPLORING
        with self.assertRaises(ValidationError):
            IdeaService.transition_status(self.user, idea, 'IMPLEMENTED')

        IdeaService.transition_status(self.user, idea, 'EXPLORING', rationale='Re-evaluating for next release')
        idea.refresh_from_db()
        self.assertIsNone(idea.rejected_at)
        self.assertEqual(idea.status_history.count(), 7)

        # Soft-delete + Permanent purge preserves IdeaStatusHistory via SET_NULL
        idea_pk = idea.pk
        bin_item = IdeaService.delete_idea(self.user, idea)
        RecycleBinService.permanent_delete(bin_item, self.user)
        preserved = list(IdeaStatusHistory.objects.filter(user=self.user, original_idea_id=idea_pk))
        self.assertEqual(len(preserved), 7)
        self.assertTrue(all(h.idea is None and h.idea_title_snapshot == 'Automated Test Runner UI' for h in preserved))


class IdeaIntegrationPrivacySearchAndViewsTests(TestCase):
    def setUp(self):
        self.user = _make_user('sec_i1', 'sec_i1@example.com')
        self.other = _make_user('sec_i2', 'sec_i2@example.com')
        self.client.force_login(self.user)

    def test_links_with_tasks_goals_notes_and_delete_restore_isolation(self):
        idea = IdeaService.create_idea(
            self.user, 'Smart Budget Alert Rules', 'Trigger alert badge when monthly spend crosses 80%.', priority='HIGH'
        )
        # Create and link real Task, Goal, and Note
        task, t_link = IdeaService.create_and_link_task(
            self.user, idea, 'Implement 80% budget badge check', priority='HIGH'
        )
        goal = GoalService.create_goal(self.user, 'Achieve 30% Savings Rate', priority='HIGH')
        g_link = IdeaService.link_goal(self.user, idea, goal)
        note, n_link = IdeaService.create_and_link_note(
            self.user, idea, 'Threshold Math Notes', 'Actual / Allocated >= 0.80 marks caution.'
        )

        # Soft-delete Idea and restore -> linked records are untouched & relationships remain intact!
        bin_item = IdeaService.delete_idea(self.user, idea)
        self.assertTrue(Task.objects.filter(pk=task.pk, is_deleted=False).exists())
        self.assertTrue(Goal.objects.filter(pk=goal.pk, is_deleted=False).exists())
        self.assertTrue(Note.objects.filter(pk=note.pk, is_deleted=False).exists())

        RecycleBinService.restore(bin_item, self.user)
        idea.refresh_from_db()
        self.assertFalse(idea.is_deleted)
        self.assertTrue(IdeaTaskLink.objects.filter(idea=idea, task=task).exists())
        self.assertTrue(IdeaGoalLink.objects.filter(idea=idea, goal=goal).exists())
        self.assertTrue(IdeaNoteLink.objects.filter(idea=idea, note=note).exists())

        # Unlink preserves underlying Task, Goal, Note
        IdeaService.unlink_task(self.user, t_link)
        IdeaService.unlink_goal(self.user, g_link)
        IdeaService.unlink_note(self.user, n_link)
        self.assertTrue(Task.objects.filter(pk=task.pk, is_deleted=False).exists())
        self.assertTrue(Goal.objects.filter(pk=goal.pk, is_deleted=False).exists())
        self.assertTrue(Note.objects.filter(pk=note.pk, is_deleted=False).exists())

        # Cross-user linking / mutation strictly denied
        foreign_task = TaskService.create_task(self.other, 'Other Task')
        foreign_note = NoteService.create_note(self.other, 'Other Note', 'Secret')
        foreign_tag = Tag.objects.create(user=self.other, name='OtherTag')
        with self.assertRaises(PermissionError):
            IdeaService.link_task(self.user, idea, foreign_task)
        with self.assertRaises(PermissionError):
            IdeaService.link_note(self.user, idea, foreign_note)
        with self.assertRaises(PermissionError):
            IdeaService.update_idea(self.user, idea, tags=[foreign_tag])
        with self.assertRaises(PermissionError):
            IdeaService.transition_status(self.other, idea, 'EXPLORING')

    def test_activity_logger_privacy_and_search_registry_isolation(self):
        cat = IdeaService.create_category(self.user, 'Stealth R&D')
        idea = IdeaService.create_idea(
            self.user,
            'ConfidentialPatentConcept99',
            'SecretNovelAlgorithmicBreakthrough99 with AlphaIdeaToken',
            category=cat,
            new_tag_names='patentable, alpha-tag',
        )
        IdeaService.transition_status(self.user, idea, 'EXPLORING', rationale='SecretFeasibilityCheck99')
        IdeaService.update_idea(
            self.user,
            idea,
            title='ConfidentialPatentConcept99',
            description='SecretUpdatedArchitecture99 with AlphaIdeaToken',
            status='IN_PROGRESS',
            rationale='SecretSprintAllocation99',
        )
        other_idea = IdeaService.create_idea(
            self.other, 'OtherUserAlphaIdeaToken', 'Owned exclusively by user 2.'
        )

        # SearchRegistry returns distinct hit for user 1 only, hides on soft-delete, returns on restore
        res_u1 = search_registry.search(self.user, 'AlphaIdeaToken')
        self.assertEqual([r['title'] for r in res_u1], ['ConfidentialPatentConcept99'])
        res_u2 = search_registry.search(self.other, 'AlphaIdeaToken')
        self.assertEqual([r['title'] for r in res_u2], ['OtherUserAlphaIdeaToken'])

        bin_item = IdeaService.delete_idea(self.user, idea)
        self.assertEqual(search_registry.search(self.user, 'AlphaIdeaToken'), [])
        RecycleBinService.restore(bin_item, self.user)
        self.assertEqual([r['title'] for r in search_registry.search(self.user, 'AlphaIdeaToken')], ['ConfidentialPatentConcept99'])

        # Strict privacy verification in ActivityLog and RecycleBinItem
        forbidden = [
            'ConfidentialPatentConcept99',
            'SecretNovelAlgorithmicBreakthrough99',
            'SecretFeasibilityCheck99',
            'SecretUpdatedArchitecture99',
            'SecretSprintAllocation99',
        ]
        logs = list(ActivityLog.objects.filter(user=self.user, module_name='ideas'))
        self.assertGreaterEqual(len(logs), 4)
        for log in logs:
            payload = json.dumps(log.changes) + ' ' + log.record_title
            for secret in forbidden:
                self.assertNotIn(secret, payload, msg=f"Private idea text '{secret}' leaked in ActivityLog: {payload}")
        self.assertNotIn('ConfidentialPatentConcept99', bin_item.record_title)
        self.assertIsNotNone(other_idea.pk)

    def test_http_end_to_end_pipeline_workflows_and_cross_user_404(self):
        # 1. Unified tabbed workspace & backwards-compatible redirects
        self.assertEqual(self.client.get(reverse('ideas:pipeline')).status_code, 200)
        self.assertEqual(self.client.get(reverse('ideas:pipeline'), {'tab': 'list'}).status_code, 200)
        self.assertEqual(self.client.get(reverse('ideas:pipeline'), {'tab': 'categories'}).status_code, 200)
        self.assertRedirects(
            self.client.get(reverse('ideas:list')),
            f"{reverse('ideas:pipeline')}?tab=list",
            fetch_redirect_response=True,
        )
        self.assertRedirects(
            self.client.get(reverse('ideas:categories')),
            f"{reverse('ideas:pipeline')}?tab=categories",
            fetch_redirect_response=True,
        )

        # 2. Create Category & Idea via HTTP POST
        self.client.post(
            reverse('ideas:category_create'),
            {'name': 'Productivity', 'description': 'Workflow upgrades', 'color': '#F97316', 'icon': 'zap'},
            follow=True,
        )
        cat = IdeaCategory.objects.get(user=self.user, name='Productivity')

        resp = self.client.post(
            reverse('ideas:create'),
            {
                'title': 'Unified Shortcut Drawer',
                'description': 'Quick modal connecting recurring tasks, notes & study sessions.',
                'category': str(cat.pk),
                'priority': 'HIGH',
                'status': 'NEW',
                'new_tags': 'ux, workflow',
                'is_pinned': 'on',
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        idea = Idea.objects.get(user=self.user, title='Unified Shortcut Drawer')
        self.assertTrue(idea.is_pinned)
        self.assertContains(resp, 'Unified Shortcut Drawer')

        # 3. Transition via HTTP POST (NEW -> EXPLORING -> IN_PROGRESS -> IMPLEMENTED)
        self.client.post(
            reverse('ideas:transition', kwargs={'pk': idea.pk}),
            {'status': 'EXPLORING', 'rationale': 'Wireframed drawer'},
            follow=True,
        )
        self.client.post(
            reverse('ideas:transition', kwargs={'pk': idea.pk}),
            {'status': 'IN_PROGRESS', 'rationale': 'Built component'},
            follow=True,
        )
        self.client.post(
            reverse('ideas:transition', kwargs={'pk': idea.pk}),
            {'status': 'IMPLEMENTED', 'rationale': 'Deployed live'},
            follow=True,
        )
        idea.refresh_from_db()
        self.assertEqual(idea.status, 'IMPLEMENTED')

        # 4. Link Task & Note via quick-create HTTP POST endpoints
        self.client.post(
            reverse('ideas:task_create', kwargs={'pk': idea.pk}),
            {'title': 'Polish shortcut drawer focus ring', 'priority': 'MEDIUM'},
            follow=True,
        )
        self.assertTrue(IdeaTaskLink.objects.filter(user=self.user, idea=idea, task__title='Polish shortcut drawer focus ring').exists())

        self.client.post(
            reverse('ideas:note_create', kwargs={'pk': idea.pk}),
            {'title': 'Drawer UX Spec', 'content': 'Trap focus and close smoothly on backdrop click.'},
            follow=True,
        )
        self.assertTrue(IdeaNoteLink.objects.filter(user=self.user, idea=idea, note__title='Drawer UX Spec').exists())

        # 5. Cross-user 404 isolation
        self.client.force_login(self.other)
        for url in [
            reverse('ideas:detail', kwargs={'pk': idea.pk}),
            reverse('ideas:edit', kwargs={'pk': idea.pk}),
            reverse('ideas:category_edit', kwargs={'pk': cat.pk}),
            reverse('ideas:category_delete', kwargs={'pk': cat.pk}),
        ]:
            self.assertEqual(self.client.get(url).status_code, 404, msg=f"Expected 404 for {url}")

    def test_pinning_sorting_and_invalid_http_transition_guard(self):
        older_pinned = IdeaService.create_idea(
            self.user, 'Pinned Alpha Concept', 'Kept pinned cleanly at top.', priority='LOW', is_pinned=True
        )
        newer_unpinned = IdeaService.create_idea(
            self.user, 'Newer Unpinned Beta', 'Created later than pinned.', priority='HIGH', is_pinned=False
        )
        ordered_pks = list(Idea.objects.filter(user=self.user, is_deleted=False).values_list('pk', flat=True))
        self.assertEqual(ordered_pks[0], older_pinned.pk)
        self.assertEqual(ordered_pks[1], newer_unpinned.pk)

        # Toggle pin off -> newer_unpinned now sorts ahead of older_pinned
        self.client.post(reverse('ideas:toggle_pin', kwargs={'pk': older_pinned.pk}), follow=True)
        older_pinned.refresh_from_db()
        self.assertFalse(older_pinned.is_pinned)

        # Invalid HTTP workflow jump (NEW -> IMPLEMENTED) shows error flash & keeps stage NEW
        bad_resp = self.client.post(
            reverse('ideas:transition', kwargs={'pk': newer_unpinned.pk}),
            {'status': 'IMPLEMENTED'},
            follow=True,
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, 'Cannot transition directly')
        newer_unpinned.refresh_from_db()
        self.assertEqual(newer_unpinned.status, 'NEW')

    def test_http_edit_category_delete_and_goal_linking_roundtrip(self):
        cat_a = IdeaService.create_category(self.user, 'Automation', color='#3B82F6')
        cat_b = IdeaService.create_category(self.user, 'Experiments', color='#10B981')
        idea = IdeaService.create_idea(self.user, 'Keyboard Palette', 'Global command palette idea.', category=cat_a)

        # Edit via HTTP POST updating title, status NEW -> EXPLORING, and new tags
        edit_resp = self.client.post(
            reverse('ideas:edit', kwargs={'pk': idea.pk}),
            {
                'title': 'Quick Command Palette',
                'description': 'Global launcher across all 10 modules.',
                'category': str(cat_a.pk),
                'priority': 'HIGH',
                'status': 'EXPLORING',
                'new_tags': 'navigation, palette',
                'rationale': 'Validated keyboard UX fit',
            },
            follow=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        idea.refresh_from_db()
        self.assertEqual(idea.title, 'Quick Command Palette')
        self.assertEqual(idea.status, 'EXPLORING')
        self.assertEqual(idea.status_history.count(), 2)

        # Link Goal via HTTP POST then soft-delete Idea -> Goal stays active!
        goal = GoalService.create_goal(self.user, 'Polish Power-User UX', priority='MEDIUM')
        self.client.post(reverse('ideas:goal_link', kwargs={'pk': idea.pk}), {'goal': str(goal.pk)}, follow=True)
        self.assertTrue(IdeaGoalLink.objects.filter(idea=idea, goal=goal).exists())

        # Reassign & delete category via HTTP POST
        self.client.post(
            reverse('ideas:category_delete', kwargs={'pk': cat_a.pk}),
            {'reassign_to': str(cat_b.pk)},
            follow=True,
        )
        idea.refresh_from_db()
        self.assertEqual(idea.category, cat_b)
        self.assertFalse(IdeaCategory.objects.filter(pk=cat_a.pk).exists())

        # Soft delete Idea via HTTP POST -> Goal remains untouched
        self.client.post(reverse('ideas:delete', kwargs={'pk': idea.pk}), follow=True)
        self.assertFalse(Idea.objects.filter(pk=idea.pk).exists())
        self.assertTrue(Goal.objects.filter(pk=goal.pk, is_deleted=False).exists())

    def test_unified_ideas_tabbed_workspace_redirects_isolation_and_mobile_filters(self):
        cat_a = IdeaService.create_category(self.user, 'Private Workspace Cat', color='#3B82F6')
        idea_a = IdeaService.create_idea(
            self.user,
            'Private Alpha Concept',
            'Scoped strictly to self.user across all Ideas tabs.',
            category=cat_a,
            priority='HIGH',
        )

        # Unified workspace renders tabs cleanly & defaults unknown ?tab= safely to pipeline
        pipe_resp = self.client.get(reverse('ideas:pipeline'), {'tab': 'invalid'})
        self.assertEqual(pipe_resp.status_code, 200)
        self.assertContains(pipe_resp, 'role="tablist"')
        self.assertContains(pipe_resp, 'Private Alpha Concept')
        self.assertContains(pipe_resp, 'data-filter-collapsible')
        self.assertContains(pipe_resp, 'aria-expanded="false"')
        self.assertNotContains(pipe_resp, 'data-filter-count=')

        # Active filter count badge appears when filters are applied on Pipeline or All Ideas tabs
        pipe_filtered = self.client.get(reverse('ideas:pipeline'), {'tab': 'pipeline', 'q': 'Alpha', 'show_rejected': '1'})
        self.assertContains(pipe_filtered, 'data-filter-count="2"')

        list_filtered = self.client.get(reverse('ideas:pipeline'), {'tab': 'list', 'q': 'Alpha', 'priority': 'HIGH'})
        self.assertEqual(list_filtered.status_code, 200)
        self.assertContains(list_filtered, 'data-filter-count="2"')
        self.assertContains(list_filtered, 'Private Alpha Concept')

        cat_tab = self.client.get(reverse('ideas:pipeline'), {'tab': 'categories'})
        self.assertEqual(cat_tab.status_code, 200)
        self.assertContains(cat_tab, 'Private Workspace Cat')

        # Backwards-compatible legacy /ideas/list/ preserves query params on redirect
        legacy_list = self.client.get(reverse('ideas:list'), {'q': 'Alpha', 'priority': 'HIGH'})
        self.assertEqual(legacy_list.status_code, 302)
        self.assertIn('tab=list', legacy_list['Location'])
        self.assertIn('q=Alpha', legacy_list['Location'])
        legacy_followed = self.client.get(reverse('ideas:list'), {'q': 'Alpha', 'priority': 'HIGH'}, follow=True)
        self.assertContains(legacy_followed, 'Private Alpha Concept')
        self.assertContains(legacy_followed, 'data-filter-count="2"')

        # Per-user isolation across ALL 3 tabs
        self.client.force_login(self.other)
        for tab in ('pipeline', 'list', 'categories'):
            other_resp = self.client.get(reverse('ideas:pipeline'), {'tab': tab})
            self.assertEqual(other_resp.status_code, 200)
            self.assertNotContains(other_resp, idea_a.title)
            self.assertNotContains(other_resp, cat_a.name)
