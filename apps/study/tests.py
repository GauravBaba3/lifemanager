from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.common.models import ActivityLog, RecycleBinItem
from apps.common.services import RecycleBinService, search_registry
from apps.goals.services import GoalService
from apps.habits.services import HabitService, get_user_today
from apps.notes.models import Note
from apps.tasks.models import Task
from apps.tasks.services import TaskService
from apps.time_tracking.models import TimeEntry
from apps.time_tracking.services import TimeTrackingService

from .models import (
    StudyGoalLink,
    StudyHabitLink,
    StudyNoteLink,
    StudySchedule,
    StudySubject,
    StudySubtopic,
    StudyTaskLink,
    StudyTopic,
)
from .services import StudyService

User = get_user_model()


def _make_user(username, email, first_day=0, tz='Asia/Kolkata'):
    u = User.objects.create_user(
        username=username,
        email=email,
        password='Password123!',
        first_name='Study',
        last_name='Tester',
    )
    u.settings.first_day_of_week = first_day
    u.settings.timezone = tz
    u.settings.save()
    return u


class StudyCurriculumAndConstraintsTests(TestCase):
    def setUp(self):
        self.user = _make_user('study_u1', 'study_u1@example.com')
        self.other = _make_user('study_u2', 'study_u2@example.com')

    def test_subject_constraints_and_soft_delete_name_reuse(self):
        # Negative target hours rejected
        with self.assertRaises(ValidationError):
            StudyService.create_subject(self.user, 'Algorithms', target_hours=Decimal('0.0'))

        algo = StudyService.create_subject(self.user, 'Algorithms', color='#2563EB', target_hours=Decimal('50.0'))

        # Duplicate active subject rejected (case-insensitive)
        with self.assertRaises(ValidationError):
            StudyService.create_subject(self.user, 'algorithms')

        # Soft-delete allows creating a new subject with the same name; restore handles collision cleanly
        bin_item = StudyService.delete_subject(self.user, algo)
        replacement = StudyService.create_subject(self.user, 'Algorithms', description='Fresh track')
        self.assertEqual(StudySubject.objects.filter(user=self.user).count(), 1)

        RecycleBinService.restore(bin_item, self.user)
        algo.refresh_from_db()
        self.assertFalse(algo.is_deleted)
        self.assertEqual(algo.name, 'Algorithms (Restored)')
        self.assertEqual(StudySubject.objects.filter(user=self.user).count(), 2)
        self.assertIsNotNone(replacement.pk)

    def test_topic_subtopic_recursive_completion_and_progress_calculation(self):
        subj = StudyService.create_subject(self.user, 'Distributed Systems')
        t_consensus = StudyService.create_topic(self.user, subj, 'Consensus Protocols', order=1)
        t_storage = StudyService.create_topic(self.user, subj, 'Storage Engines', order=2)

        # Leaf topic toggled manually -> 50% subject completion
        StudyService.toggle_topic_completion(self.user, t_storage)
        prog = StudyService.get_subject_progress(subj)
        self.assertEqual(prog['completed_topics'], 1)
        self.assertEqual(prog['total_topics'], 2)
        self.assertEqual(prog['progress_pct'], 50)

        # Add subtopics to t_consensus -> parent progress calculated dynamically
        s1 = StudyService.create_subtopic(self.user, t_consensus, 'Raft Leader Election')
        s2 = StudyService.create_subtopic(self.user, t_consensus, 'Multi-Paxos')

        StudyService.toggle_subtopic_completion(self.user, s1)
        t_consensus.refresh_from_db()
        self.assertFalse(t_consensus.is_completed)
        self.assertEqual(t_consensus.progress_percentage, 50)
        # Avg of 50% and 100% = 75%
        self.assertEqual(StudyService.get_subject_progress(subj)['progress_pct'], 75)

        StudyService.toggle_subtopic_completion(self.user, s2)
        t_consensus.refresh_from_db()
        self.assertTrue(t_consensus.is_completed)
        self.assertEqual(StudyService.get_subject_progress(subj)['progress_pct'], 100)

        # Adding a NEW incomplete subtopic automatically reopens completed parent topic
        s3 = StudyService.create_subtopic(self.user, t_consensus, 'Byzantine Fault Tolerance')
        t_consensus.refresh_from_db()
        self.assertFalse(t_consensus.is_completed)
        self.assertEqual(t_consensus.progress_percentage, 67)

        # Soft-deleting the incomplete subtopic s3 re-completes parent topic automatically
        StudyService.delete_subtopic(self.user, s3)
        t_consensus.refresh_from_db()
        self.assertTrue(t_consensus.is_completed)
        self.assertEqual(t_consensus.progress_percentage, 100)

    def test_schedule_validation_constraints_and_planner_weekday_settings(self):
        sun_user = _make_user('study_sun', 'study_sun@example.com', first_day=6)
        sat_user = _make_user('study_sat', 'study_sat@example.com', first_day=5)

        subj_sun = StudyService.create_subject(sun_user, 'DBMS')
        subj_sat = StudyService.create_subject(sat_user, 'Compiler Design')
        topic_sun = StudyService.create_topic(sun_user, subj_sun, 'Indexing & B+ Trees')

        # Invalid time range (end <= start) and non-positive duration rejected
        with self.assertRaises(ValidationError):
            StudyService.create_schedule(
                sun_user, subj_sun, date(2026, 11, 26), allocated_minutes=60,
                start_time=time(18, 0), end_time=time(17, 0),
            )
        with self.assertRaises(ValidationError):
            StudyService.create_schedule(sun_user, subj_sun, date(2026, 11, 26), allocated_minutes=0)

        sc = StudyService.create_schedule(
            sun_user, subj_sun, date(2026, 11, 26), allocated_minutes=90, topic=topic_sun,
            start_time=time(9, 0), end_time=time(10, 30), notes='B+Tree splits & merges',
        )
        self.assertEqual(sc.formatted_allocated, '1h 30m')

        # 2026-11-26 is Thursday: Sunday start -> Nov 22..28; Saturday start -> Nov 21..27
        sun_win = StudyService.get_planner_window(sun_user, mode='weekly', anchor_date=date(2026, 11, 26))
        self.assertEqual((sun_win['start_date'], sun_win['end_date']), (date(2026, 11, 22), date(2026, 11, 28)))
        self.assertEqual(sun_win['total_planned_minutes'], 90)
        self.assertEqual(sun_win['formatted_planned_total'], '1h 30m')

        sat_win = StudyService.get_planner_window(sat_user, mode='weekly', anchor_date=date(2026, 11, 26))
        self.assertEqual((sat_win['start_date'], sat_win['end_date']), (date(2026, 11, 21), date(2026, 11, 27)))
        self.assertIsNotNone(subj_sat.pk)


class StudyTimeTrackingAndModuleIntegrationTests(TestCase):
    def setUp(self):
        self.user = _make_user('int_u1', 'int_u1@example.com')
        self.other = _make_user('int_u2', 'int_u2@example.com')

    def test_manual_hours_and_purge_snapshot_preservation(self):
        subj = StudyService.create_subject(self.user, 'System Design', color='#6366F1', target_hours=Decimal('20.0'))
        topic = StudyService.create_topic(self.user, subj, 'Caching & CDN')
        sub = StudyService.create_subtopic(self.user, topic, 'Write-Through vs Write-Back')

        first_entry = TimeTrackingService.create_manual_entry(
            self.user,
            study_subject=subj,
            study_topic=topic,
            study_subtopic=sub,
            entry_date=date(2026, 11, 26),
            duration_minutes=60,
            notes='Reviewed eviction policies cleanly',
        )
        self.assertEqual(first_entry.target_type, 'STUDY')
        self.assertEqual(first_entry.duration_seconds, 3600)
        self.assertEqual(first_entry.study_subject, subj)
        self.assertEqual(first_entry.effective_target_title, 'System Design · Caching & CDN · Write-Through vs Write-Back')

        # Second manual study time log entry via TimeTrackingService (90 mins = 5400s)
        manual_entry = TimeTrackingService.create_manual_entry(
            self.user,
            study_subject=subj,
            study_topic=topic,
            entry_date=date(2026, 11, 26),
            duration_minutes=90,
            notes='Implemented LRU cache in Python',
        )

        # Subject time summary: 60m + 90m = 2h 30m (2.5 hrs of 20.0h target)
        tsum = StudyService.get_subject_time_summary(self.user, subj)
        self.assertEqual(tsum['total_seconds'], 9000)
        self.assertEqual(tsum['formatted_total'], '2h 30m')
        self.assertEqual(tsum['total_hours'], Decimal('2.5'))
        self.assertEqual(tsum['entry_count'], 2)

        # Soft-delete subject then PERMANENTLY PURGE -> historical study TimeEntry snapshots remain!
        bin_subj = StudyService.delete_subject(self.user, subj)
        RecycleBinService.permanent_delete(bin_subj, self.user)

        first_entry.refresh_from_db()
        manual_entry.refresh_from_db()
        self.assertIsNone(first_entry.study_subject)
        self.assertIsNone(manual_entry.study_subject)
        self.assertEqual(first_entry.category_name_snapshot, 'System Design')
        self.assertEqual(first_entry.target_title_snapshot, 'System Design · Caching & CDN · Write-Through vs Write-Back')
        self.assertEqual(manual_entry.target_title_snapshot, 'System Design · Caching & CDN')

        analytics = StudyService.get_study_hours_analytics(self.user, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(analytics['total_seconds'], 9000)
        self.assertEqual(analytics['subject_breakdown'][0]['name'], 'System Design')

    def test_integrations_with_tasks_goals_habits_and_notes_without_duplication(self):
        subj = StudyService.create_subject(self.user, 'Machine Learning', color='#10B981')
        topic = StudyService.create_topic(self.user, subj, 'Gradient Descent')

        # 1. Create study task -> creates real Task in apps.tasks + StudyTaskLink
        task, t_link = StudyService.create_and_link_study_task(
            self.user, subj, 'Derive Backprop Equations', priority='HIGH', due_date=date(2026, 11, 28), topic=topic
        )
        self.assertEqual(Task.objects.filter(user=self.user, title='Derive Backprop Equations').count(), 1)
        self.assertEqual(t_link.topic, topic)

        # Time logged on linked Task rolls up into Subject study time once (never double-counted)
        TimeTrackingService.create_manual_entry(
            self.user, task=task, entry_date=date(2026, 11, 26), duration_minutes=45
        )
        self.assertEqual(StudyService.get_subject_time_summary(self.user, subj)['total_seconds'], 2700)

        # 2. Link Goal from apps.goals
        goal = GoalService.create_goal(self.user, 'Publish ML Capstone', priority='HIGH')
        g_link = StudyService.link_goal(self.user, subj, goal, topic=topic)
        self.assertEqual(g_link.goal, goal)

        # 3. Link Habit from apps.habits
        habit = HabitService.create_habit(self.user, 'Daily 1 Paper Review', frequency='DAILY')
        h_link = StudyService.link_habit(self.user, subj, habit)
        self.assertEqual(h_link.habit, habit)

        # 4. Create revision note -> creates real Note in apps.notes + StudyNoteLink
        note, n_link = StudyService.create_and_link_study_note(
            self.user, subj, 'Adam Optimizer Notes', 'Momentum + RMSProp bias correction.', topic=topic
        )
        self.assertEqual(Note.objects.filter(user=self.user, title='Adam Optimizer Notes').count(), 1)
        self.assertEqual(n_link.topic, topic)

        # Unlinking preserves underlying Task, Goal, Habit, and Note records
        StudyService.unlink_study_task(self.user, t_link)
        StudyService.unlink_study_note(self.user, n_link)
        self.assertTrue(Task.objects.filter(pk=task.pk, is_deleted=False).exists())
        self.assertTrue(Note.objects.filter(pk=note.pk, is_deleted=False).exists())

        # Cross-user linking strictly blocked with PermissionError
        foreign_task = TaskService.create_task(self.other, 'Other Task')
        with self.assertRaises(PermissionError):
            StudyService.link_existing_task(self.user, subj, foreign_task)
        with self.assertRaises(PermissionError):
            StudyService.link_goal(self.other, subj, goal)


class StudyPrivacySearchRecycleAndHttpTests(TestCase):
    def setUp(self):
        self.user = _make_user('sec_u1', 'sec_u1@example.com')
        self.other = _make_user('sec_u2', 'sec_u2@example.com')
        self.client.force_login(self.user)

    def test_activity_logger_and_recycle_bin_privacy_no_leak(self):
        subj = StudyService.create_subject(
            self.user, 'SecretUPSCMains99', description='ConfidentialEssayStrategy99', target_hours=Decimal('100.0')
        )
        topic = StudyService.create_topic(self.user, subj, 'SecretEthicsCaseStudies99', description='PrivateCaseBank99')
        sub = StudyService.create_subtopic(self.user, topic, 'SecretDoctrineSubtopic99', notes='PrivateKeyQuotes99')
        sched = StudyService.create_schedule(
            self.user, subj, date(2026, 11, 26), allocated_minutes=90, topic=topic, subtopic=sub,
            notes='PrivateMockTarget99',
        )
        entry = TimeTrackingService.create_manual_entry(
            self.user, study_subject=subj, study_topic=topic, entry_date=date(2026, 11, 26),
            duration_minutes=60, notes='PrivateAnswerWriting99',
        )

        # Soft delete schedule, entry, subtopic, topic, and subject
        StudyService.delete_schedule(self.user, sched)
        TimeTrackingService.delete_manual_entry(self.user, entry)
        StudyService.delete_subtopic(self.user, sub)
        StudyService.delete_topic(self.user, topic)
        StudyService.delete_subject(self.user, subj)

        forbidden_tokens = [
            'SecretUPSCMains99',
            'ConfidentialEssayStrategy99',
            'SecretEthicsCaseStudies99',
            'PrivateCaseBank99',
            'SecretDoctrineSubtopic99',
            'PrivateKeyQuotes99',
            'PrivateMockTarget99',
            'PrivateAnswerWriting99',
        ]
        logs = list(ActivityLog.objects.filter(user=self.user, module_name__in=('study', 'time_tracking')))
        self.assertGreaterEqual(len(logs), 8)
        for log in logs:
            combined = json.dumps(log.changes) + ' ' + log.record_title
            for tok in forbidden_tokens:
                self.assertNotIn(tok, combined, msg=f"Sensitive study data '{tok}' leaked in ActivityLog: {combined}")

        rb_items = list(RecycleBinItem.objects.filter(user=self.user, module_name__in=('study', 'time_tracking')))
        self.assertGreaterEqual(len(rb_items), 4)
        for rb in rb_items:
            for tok in forbidden_tokens:
                self.assertNotIn(tok, rb.record_title, msg=f"Sensitive study data '{tok}' leaked in RecycleBinItem: {rb.record_title}")

    def test_search_registry_isolation_and_subtree_soft_delete_hiding(self):
        subj1 = StudyService.create_subject(self.user, 'Quantum Mechanics AlphaToken')
        top1 = StudyService.create_topic(self.user, subj1, 'Wave Equations AlphaToken')
        sub1 = StudyService.create_subtopic(self.user, top1, 'Schrodinger Operator AlphaToken')

        subj2 = StudyService.create_subject(self.other, 'Organic Chemistry AlphaToken')

        res_u1 = search_registry.search(self.user, 'AlphaToken')
        titles_u1 = [r['title'] for r in res_u1]
        self.assertIn('Quantum Mechanics AlphaToken', titles_u1)
        self.assertIn('Wave Equations AlphaToken', titles_u1)
        self.assertIn('Schrodinger Operator AlphaToken', titles_u1)
        self.assertNotIn('Organic Chemistry AlphaToken', titles_u1)

        # User 2 must never see User 1's curriculum items
        res_u2 = search_registry.search(self.other, 'AlphaToken')
        titles_u2 = [r['title'] for r in res_u2]
        self.assertEqual(titles_u2, ['Organic Chemistry AlphaToken'])

        # Soft-deleting subject removes subject AND child topics/subtopics from search immediately
        bin_s = StudyService.delete_subject(self.user, subj1)
        after_del = search_registry.search(self.user, 'AlphaToken')
        self.assertEqual(after_del, [])

        # Restoring subject brings back entire subtree intact!
        RecycleBinService.restore(bin_s, self.user)
        after_restore = [r['title'] for r in search_registry.search(self.user, 'AlphaToken')]
        self.assertIn('Quantum Mechanics AlphaToken', after_restore)
        self.assertIn('Wave Equations AlphaToken', after_restore)
        self.assertIn('Schrodinger Operator AlphaToken', after_restore)
        self.assertIsNotNone(sub1.pk)
        self.assertIsNotNone(subj2.pk)

    def test_http_end_to_end_study_workflows_and_404_isolation(self):
        # 1. Dashboard & Subject creation
        self.assertEqual(self.client.get(reverse('study:dashboard')).status_code, 200)
        resp = self.client.post(
            reverse('study:subject_create'),
            {'name': 'Operating Systems', 'color': '#3B82F6', 'icon': 'cpu', 'target_hours': '30.0', 'description': 'Kernels & concurrency'},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        subj = StudySubject.objects.get(user=self.user, name='Operating Systems')

        # 2. Topic & Subtopic HTTP creation + toggles
        self.client.post(reverse('study:topic_create', kwargs={'subject_pk': subj.pk}), {'name': 'Memory Management', 'order': '1'}, follow=True)
        topic = StudyTopic.objects.get(user=self.user, subject=subj, name='Memory Management')

        self.client.post(reverse('study:subtopic_create', kwargs={'topic_pk': topic.pk}), {'name': 'Virtual Memory & Paging', 'order': '1'}, follow=True)
        sub = StudySubtopic.objects.get(user=self.user, topic=topic, name='Virtual Memory & Paging')

        self.client.post(reverse('study:subtopic_toggle', kwargs={'pk': sub.pk}), follow=True)
        topic.refresh_from_db()
        self.assertTrue(topic.is_completed)

        today_str = get_user_today(self.user).isoformat()

        # 3. Schedule study session via HTTP POST
        self.client.post(
            reverse('study:schedule_create'),
            {
                'subject': str(subj.pk),
                'topic': str(topic.pk),
                'scheduled_date': today_str,
                'allocated_minutes': '75',
                'notes': 'Read OSTEP paging chapters',
            },
            follow=True,
        )
        sched = StudySchedule.objects.get(user=self.user, subject=subj)
        self.assertContains(self.client.get(reverse('study:dashboard'), {'tab': 'planner', 'mode': 'daily', 'date': today_str}), 'Operating Systems')

        # 4. Log manual study hours via HTTP POST -> backed by TimeEntry(target_type='STUDY')
        self.client.post(
            reverse('study:hours_log'),
            {
                'subject': str(subj.pk),
                'topic': str(topic.pk),
                'date': today_str,
                'duration_minutes': '90',
                'notes': 'Implemented page table simulator',
            },
            follow=True,
        )
        self.assertTrue(TimeEntry.objects.filter(user=self.user, target_type='STUDY', study_subject=subj).exists())
        self.assertContains(self.client.get(reverse('study:dashboard'), {'tab': 'hours'}), '1h 30m')

        # 5. Quick create Study Task & Revision Note via HTTP POST
        self.client.post(
            reverse('study:study_task_create', kwargs={'subject_pk': subj.pk}),
            {'title': 'Complete TLB Lab', 'priority': 'HIGH', 'topic': str(topic.pk)},
            follow=True,
        )
        self.assertTrue(StudyTaskLink.objects.filter(user=self.user, subject=subj, task__title='Complete TLB Lab').exists())

        self.client.post(
            reverse('study:study_note_create', kwargs={'subject_pk': subj.pk}),
            {'title': 'TLB Miss Penalties', 'content': 'Hardware vs OS managed TLBs', 'topic': str(topic.pk)},
            follow=True,
        )
        self.assertTrue(StudyNoteLink.objects.filter(user=self.user, subject=subj, note__title='TLB Miss Penalties').exists())

        # 6. Log study hours manually via study:hours_log (timer workspace retired)
        hours_resp = self.client.post(
            reverse('study:hours_log'),
            {'subject': str(subj.pk), 'topic': str(topic.pk), 'date': get_user_today(self.user).isoformat(), 'duration_minutes': '60', 'notes': 'Focused study'},
            follow=True,
        )
        self.assertEqual(hours_resp.status_code, 200)
        self.assertTrue(TimeEntry.objects.filter(user=self.user, target_type='STUDY', study_subject=subj).exists())

        # 7. Cross-user 404 protection across all routes
        self.client.force_login(self.other)
        protected_urls = [
            reverse('study:subject_detail', kwargs={'pk': subj.pk}),
            reverse('study:subject_edit', kwargs={'pk': subj.pk}),
            reverse('study:topic_edit', kwargs={'pk': topic.pk}),
            reverse('study:subtopic_edit', kwargs={'pk': sub.pk}),
            reverse('study:schedule_edit', kwargs={'pk': sched.pk}),
        ]
        for url in protected_urls:
            self.assertEqual(self.client.get(url).status_code, 404, msg=f"Expected 404 for {url}")

    def test_topic_restore_archive_midnight_hours_and_service_permissions(self):
        subj = StudyService.create_subject(self.user, 'Networking', target_hours=Decimal('10.0'))
        t1 = StudyService.create_topic(self.user, subj, 'TCP Congestion Control')
        t2 = StudyService.create_topic(self.user, subj, 'HTTP/3 & QUIC')
        StudyService.toggle_topic_completion(self.user, t1)
        self.assertEqual(StudyService.get_subject_progress(subj)['progress_pct'], 50)

        # Delete incomplete t2 -> subject progress jumps cleanly to 100%, then restore restores 50%
        bin_t2 = StudyService.delete_topic(self.user, t2)
        self.assertEqual(StudyService.get_subject_progress(subj)['progress_pct'], 100)
        RecycleBinService.restore(bin_t2, self.user)
        self.assertEqual(StudyService.get_subject_progress(subj)['progress_pct'], 50)

        # Midnight crossing study session (23:00 to 01:00 = 120 mins across 2 days)
        TimeTrackingService.create_manual_entry(
            self.user,
            study_subject=subj,
            study_topic=t1,
            entry_date=date(2026, 11, 25),
            start_time=time(23, 0),
            end_time=time(1, 0),
            crosses_midnight=True,
        )
        tt_analytics = TimeTrackingService.get_range_analytics(self.user, date(2026, 11, 25), date(2026, 11, 26))
        self.assertEqual(tt_analytics['net_total_seconds'], 7200)
        nov25 = TimeTrackingService.get_range_analytics(self.user, date(2026, 11, 25), date(2026, 11, 25))
        nov26 = TimeTrackingService.get_range_analytics(self.user, date(2026, 11, 26), date(2026, 11, 26))
        self.assertEqual(nov25['net_total_seconds'], 3600)
        self.assertEqual(nov26['net_total_seconds'], 3600)

        # Archive toggle & cross-user PermissionError checks across services
        StudyService.toggle_archive_subject(self.user, subj)
        subj.refresh_from_db()
        self.assertTrue(subj.is_archived)

        sched = StudyService.create_schedule(self.user, subj, date(2026, 11, 26), allocated_minutes=45)
        with self.assertRaises(PermissionError):
            StudyService.update_subject(self.other, subj, name='Hack')
        with self.assertRaises(PermissionError):
            StudyService.toggle_topic_completion(self.other, t1)
        with self.assertRaises(PermissionError):
            StudyService.toggle_schedule_completion(self.other, sched)
        with self.assertRaises(PermissionError):
            StudyService.delete_schedule(self.other, sched)

    def test_hours_edit_delete_and_schedule_edit_http(self):
        subj = StudyService.create_subject(self.user, 'Databases')
        topic = StudyService.create_topic(self.user, subj, 'MVCC & Isolation')
        entry = TimeTrackingService.create_manual_entry(
            self.user, study_subject=subj, study_topic=topic, entry_date=date(2026, 11, 26), duration_minutes=60
        )
        self.client.post(
            reverse('study:hours_edit', kwargs={'pk': entry.pk}),
            {'subject': str(subj.pk), 'topic': str(topic.pk), 'date': '2026-11-26', 'duration_minutes': '105', 'notes': 'Updated study block'},
            follow=True,
        )
        entry.refresh_from_db()
        self.assertEqual(entry.duration_seconds, 6300)

        self.client.post(reverse('study:hours_delete', kwargs={'pk': entry.pk}), follow=True)
        entry.refresh_from_db()
        self.assertTrue(entry.is_deleted)

        sched = StudyService.create_schedule(self.user, subj, date(2026, 11, 26), allocated_minutes=60)
        self.client.post(
            reverse('study:schedule_edit', kwargs={'pk': sched.pk}),
            {'subject': str(subj.pk), 'scheduled_date': '2026-11-27', 'allocated_minutes': '90', 'notes': 'Rescheduled study prep'},
            follow=True,
        )
        sched.refresh_from_db()
        self.assertEqual(sched.allocated_minutes, 90)
        self.assertEqual(sched.scheduled_date, date(2026, 11, 27))

    def test_unified_study_workspace_tabs_redirects_and_isolation(self):
        today = get_user_today(self.user)
        today_str = today.isoformat()
        subj = StudyService.create_subject(self.user, 'Physics Alpha', target_hours=Decimal('20.0'))
        topic = StudyService.create_topic(self.user, subj, 'Wave Optics')
        StudyService.create_schedule(self.user, subj, today, allocated_minutes=60, topic=topic, notes='Quantum Wave Session')
        TimeTrackingService.create_manual_entry(
            self.user,
            study_subject=subj,
            study_topic=topic,
            entry_date=today,
            duration_minutes=90,
            notes='Solved wave optics problems',
        )

        other_subj = StudyService.create_subject(self.other, 'Secret Chemistry')
        other_topic = StudyService.create_topic(self.other, other_subj, 'Secret Bonding')
        StudyService.create_schedule(self.other, other_subj, today, allocated_minutes=45, topic=other_topic, notes='Private Chem Plan')

        # 1. All 4 tabs + 'hub' alias + invalid tab fallback render 200 without leaking other user data
        for tab in ('overview', 'hub', 'subjects', 'planner', 'hours', 'invalid_tab'):
            resp = self.client.get(reverse('study:dashboard'), {'tab': tab})
            self.assertEqual(resp.status_code, 200, msg=f"Expected 200 for tab={tab}")
            self.assertContains(resp, 'class="workspace-tabs"')
            self.assertContains(resp, 'Physics Alpha')
            self.assertNotContains(resp, 'Secret Chemistry')

        self.assertContains(self.client.get(reverse('study:dashboard'), {'tab': 'hours'}), '1h 30m')

        # 2. Collapsible mobile filter markup and active filter counts on subjects & hours tabs
        for tab_url, params, expected_count in (
            (reverse('study:dashboard'), {'tab': 'subjects', 'q': 'Physics'}, '1'),
            (reverse('study:dashboard'), {'tab': 'hours', 'period': 'weekly'}, '1'),
        ):
            filtered = self.client.get(tab_url, params)
            self.assertEqual(filtered.status_code, 200)
            self.assertContains(filtered, 'data-filter-collapsible')
            self.assertContains(filtered, 'data-filter-toggle')
            self.assertContains(filtered, f'data-filter-count="{expected_count}"')

        # 3. Legacy Study URLs return 302 query-preserving redirects into ?tab=...
        legacy_cases = [
            (reverse('study:subjects'), {'q': 'Physics', 'status': 'active'}, 'subjects'),
            (reverse('study:planner'), {'mode': 'daily', 'date': today_str}, 'planner'),
            (reverse('study:hours'), {'period': 'weekly', 'subject': str(subj.pk)}, 'hours'),
        ]
        for url, params, expected_tab in legacy_cases:
            redir = self.client.get(url, params)
            self.assertEqual(redir.status_code, 302, msg=f"Expected 302 redirect for {url}")
            parsed = urlparse(redir['Location'])
            self.assertEqual(parsed.path, reverse('study:dashboard'))
            qs = parse_qs(parsed.query)
            self.assertEqual(qs.get('tab'), [expected_tab])
            for key, val in params.items():
                self.assertEqual(qs.get(key), [val])
            followed = self.client.get(url, params, follow=True)
            self.assertEqual(followed.status_code, 200)

        # 4. Cross-user isolation across all Study workspace tabs and subject query param
        self.client.force_login(self.other)
        for tab in ('overview', 'subjects', 'planner', 'hours'):
            other_resp = self.client.get(
                reverse('study:dashboard'),
                {'tab': tab, 'subject': str(subj.pk)},
            )
            self.assertEqual(other_resp.status_code, 200)
            self.assertNotContains(other_resp, 'Physics Alpha')
            self.assertNotContains(other_resp, 'Quantum Wave Session')
            self.assertNotContains(other_resp, '1h 30m')

