from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger
from psycopg2 import IntegrityError

from .common import DockCase
from .test_operations import TestOperations


@tagged('post_install', '-at_install')
class TestPhase4(DockCase):
    at = TestOperations.at
    booking = TestOperations.booking
    call = TestOperations.call
    arrived = TestOperations.arrived
    started = TestOperations.started
    completed = TestOperations.completed
    correction = TestOperations.correction

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['gt.dock.schedule.line'].create([
            dict(schedule_id=cls.schedule.id, weekday=str(i), opening_time=0, closing_time=24) for i in range(7)])
        cls.partner = cls.env['res.partner'].create(dict(name='Authorized carrier', email='carrier@example.invalid', company_id=cls.company_a.id))
        cls.N = cls.env['gt.dock.notification']

    def enable(self, external=False):
        self.schedule.write(dict(notification_internal=True, notification_owner_id=self.users['manager'].id,
            notification_external=external, notification_confirmed=True, notification_rescheduled=True,
            notification_cancelled=True, notification_partner_ids=[Command.set(self.partner.ids)]))

    def monitor(self, b, time='2027-01-04 09:42:00'):
        with self.at(time):
            self.env['gt.dock.door']._lock_warehouses(b.warehouse_id)
            self.N._reconcile(b, fields.Datetime.now())

    def process(self, time='2027-01-04 09:42:00'):
        with self.at(time): self.N._cron_process()

    def notes(self, b, kind=None):
        return self.N.search([('booking_id', '=', b.id)] + ([('notification_type', '=', kind)] if kind else []))

    def workspace(self, role='manager', **extra):
        return self.as_user(self.env['gt.dock.workspace'], role).create(dict(company_id=self.company_a.id,
            warehouse_id=self.a1.id, start_datetime='2027-01-04 09:00:00', end_datetime='2027-01-04 11:00:00', **extra))

    def test_default_policies_and_no_historical_enrollment(self):
        self.assertFalse(self.schedule.notification_external)
        self.assertFalse(self.schedule.notification_internal)
        b = self.booking(carrier_id=self.partner.id)
        self.enable(True)
        self.process()
        self.assertFalse(self.notes(b))

    def test_event_outbox_and_unique_mail_queue(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        self.assertFalse(self.notes(b))  # durable event envelope, no synchronous mail work
        self.assertTrue(b.event_ids.filtered(lambda e:e.event_type == 'confirmed').notification_envelope['external'])
        self.process()
        n = self.notes(b, 'confirmed')
        self.assertEqual(len(n), 1)
        self.assertEqual(n.state, 'queued')
        self.assertEqual(n.mail_mail_id.state, 'outgoing')
        mail_id = n.mail_mail_id.id
        self.process()
        self.assertEqual(n.mail_mail_id.id, mail_id)
        self.assertEqual(n.recipient_email, 'carrier@example.invalid')
        self.assertFalse(n.mail_mail_id.auto_delete)
        self.assertFalse(n.mail_mail_id.recipient_ids)
        self.assertIn('2027-01-04 09:00 UTC', n.mail_mail_id.body_html)

    def test_reschedule_old_new_and_suppress_stale(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        old = (b.dock_id.id, b.planned_start, b.planned_end, b.reschedule_count)
        b._reschedule(self.unloading, '2027-01-04 11:00:00', '2027-01-04 12:00:00', 'Internal secret reason', old)
        self.process()
        self.assertEqual(self.notes(b, 'confirmed').state, 'skipped')
        n = self.notes(b, 'rescheduled')
        self.assertEqual(n.state, 'queued')
        for value in ('09:00 UTC', '11:00 UTC', 'BOTH', 'UNLOAD'):
            self.assertIn(value, n.snapshot_html)
        self.assertNotIn('Internal secret', n.mail_mail_id.body_html)

    def test_cancellation_historical_values_and_draft_suppression(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        b.action_cancel('Sensitive internal cancellation reason')
        self.process()
        n = self.notes(b, 'cancelled')
        self.assertEqual(n.state, 'queued')
        self.assertIn('Previous start', n.snapshot_html)
        self.assertNotIn('Sensitive internal', n.snapshot_html)
        draft = self.booking(confirm=False, carrier_id=self.partner.id)
        draft.action_cancel('Draft abandoned')
        self.process()
        self.assertFalse(self.notes(draft))

    def test_rollback_event_has_no_outbox_or_notification(self):
        self.enable(True)
        b = self.booking(confirm=False, carrier_id=self.partner.id)
        with self.assertRaises(RuntimeError), self.env.cr.savepoint():
            b.action_confirm()
            raise RuntimeError('rollback confirmation')
        b.invalidate_recordset()
        self.assertEqual(b.state, 'draft')
        self.process()
        self.assertFalse(self.notes(b))

    def test_intent_failure_is_recoverable_from_committed_event(self):
        self.enable(True)
        with patch.object(type(self.N), '_intent', side_effect=RuntimeError('intent unavailable')):
            b = self.booking(carrier_id=self.partner.id)  # lifecycle independent of intent processing
            with self.assertRaises(RuntimeError), self.env.cr.savepoint(): self.process()
        self.assertEqual(b.state, 'confirmed')
        self.process()
        self.assertEqual(self.notes(b, 'confirmed').state, 'queued')

    def test_template_failure_bounded_retry_and_secure_error(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        with patch.object(type(self.env['mail.template']), 'send_mail', side_effect=RuntimeError('password=secret')):
            for time in ('09:42:00', '09:47:00', '09:57:00', '10:30:00'):
                self.process('2027-01-04 ' + time)
        n = self.notes(b, 'confirmed')
        self.assertEqual(n.state, 'failed')
        self.assertEqual(n.attempt_count, 3)
        self.assertNotIn('secret', n.last_error)
        self.assertFalse(n.mail_mail_id)
        self.as_user(n).action_retry_preparation()
        self.process()
        self.assertEqual(n.state, 'queued')
        self.assertEqual(b.state, 'confirmed')

    def test_queue_creation_then_state_failure_rolls_back_mail(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        original = type(self.N)._set
        def fail(record, **values):
            if values.get('state') == 'queued': raise RuntimeError('state write failed')
            return original(record, **values)
        before = self.env['mail.mail'].search_count([])
        with patch.object(type(self.N), '_set', fail): self.process()
        n = self.notes(b, 'confirmed')
        self.assertEqual(n.state, 'failed')
        self.assertFalse(n.mail_mail_id)
        self.assertEqual(self.env['mail.mail'].search_count([]), before)
        self.process('2027-01-04 09:47:00')
        self.assertEqual(n.state, 'queued')

    def test_waiting_exact_boundary_and_resolution(self):
        self.enable()
        b = self.arrived()
        self.monitor(b, '2027-01-04 09:29:00')
        self.assertFalse(self.notes(b, 'excessive_waiting'))
        self.monitor(b, '2027-01-04 09:30:00')
        self.process()
        n = self.notes(b, 'excessive_waiting')
        self.assertEqual(len(n), 1)
        self.assertTrue(n.mail_activity_id)
        self.monitor(b)
        self.process()
        self.assertEqual(len(self.notes(b, 'excessive_waiting')), 1)
        self.call(b, 'action_start_operation', '2027-01-04 09:50:00')
        self.monitor(b, '2027-01-04 09:51:00')
        self.assertFalse(n.condition_active)
        self.assertTrue(n.resolved_datetime)
        self.assertEqual(b.waiting_minutes, 50)

    def test_manual_acknowledgment_does_not_recreate(self):
        self.enable()
        b = self.arrived()
        self.monitor(b)
        self.process()
        n = self.notes(b, 'excessive_waiting')
        n.mail_activity_id.action_feedback(feedback='Reviewed by operator')
        self.monitor(b)
        self.process()
        self.assertEqual(len(self.notes(b, 'excessive_waiting')), 1)
        self.assertTrue(n.condition_active)
        self.assertEqual(n.state, 'completed')

    def test_manual_activity_deletion_does_not_recreate(self):
        self.enable()
        b = self.arrived()
        self.monitor(b)
        self.process()
        n = self.notes(b, 'excessive_waiting')
        n.mail_activity_id.unlink()
        self.monitor(b)
        self.process()
        self.assertFalse(n.mail_activity_id)
        self.assertEqual(len(self.notes(b, 'excessive_waiting')), 1)

    def test_overrun_exact_end_and_completion(self):
        self.enable()
        b = self.started()
        self.monitor(b, '2027-01-04 10:00:00')
        self.assertFalse(self.notes(b, 'active_overrun'))
        self.monitor(b, '2027-01-04 10:25:00')
        self.process('2027-01-04 10:25:00')
        n = self.notes(b, 'active_overrun')
        self.assertEqual(len(n), 1)
        self.assertEqual(b.state, 'in_progress')
        self.assertIn('25.0', n.mail_activity_id.note)
        self.call(b, 'action_complete_operation', '2027-01-04 10:30:00')
        self.monitor(b, '2027-01-04 10:31:00')
        self.assertFalse(n.condition_active)
        self.assertEqual(b.overrun_minutes, 30)

    def test_no_show_grace_boundary_and_arrival(self):
        self.enable()
        b = self.booking()
        self.monitor(b, '2027-01-04 09:29:00')
        self.assertFalse(self.notes(b, 'no_show_candidate'))
        self.monitor(b, '2027-01-04 09:30:00')
        self.process()
        n = self.notes(b, 'no_show_candidate')
        self.assertEqual(n.recipient_user_id, self.users['manager'])
        self.assertEqual(b.state, 'confirmed')
        self.call(b, 'action_register_arrival', '2027-01-04 09:45:00')
        self.monitor(b, '2027-01-04 09:46:00')
        self.assertFalse(n.condition_active)

    def test_no_show_reschedule_new_episode_cancellation(self):
        self.enable()
        b = self.booking()
        self.monitor(b)
        self.process()
        old = self.notes(b, 'no_show_candidate')
        b._reschedule(self.both, '2027-01-04 11:00:00', '2027-01-04 12:00:00', 'New arrival slot',
            (b.dock_id.id, b.planned_start, b.planned_end, b.reschedule_count))
        self.monitor(b)
        self.assertFalse(old.condition_active)
        self.monitor(b, '2027-01-04 11:30:00')
        self.assertEqual(len(self.notes(b, 'no_show_candidate')), 2)
        b.action_cancel('Cancelled')
        self.monitor(b, '2027-01-04 11:31:00')
        self.assertFalse(any(self.notes(b, 'no_show_candidate').mapped('condition_active')))

    def test_no_show_manager_closure_resolves(self):
        self.enable()
        b = self.booking()
        self.monitor(b)
        self.call(b, 'action_no_show', '2027-01-04 09:45:00', None, 'No vehicle')
        self.monitor(b)
        self.assertEqual(b.state, 'no_show')
        self.assertFalse(self.notes(b, 'no_show_candidate').condition_active)

    def test_late_event_original_classification_survives_correction(self):
        self.enable()
        b = self.booking()
        self.call(b, 'action_register_arrival', '2027-01-04 09:16:00')
        self.process()
        n = self.notes(b, 'late_arrival')
        self.assertEqual(len(n), 1)
        self.correction(b, {'actual_arrival': '2027-01-04 09:10:00'})
        self.process()
        self.assertEqual(len(self.notes(b, 'late_arrival')), 1)
        self.assertFalse(b.is_late_arrival)
        self.assertIn('09:16:00', n.event_id.operational_snapshot['actual_arrival'])

    def test_late_exact_grace_no_alert(self):
        self.enable()
        b = self.booking()
        self.call(b, 'action_register_arrival', '2027-01-04 09:15:00')
        self.process()
        self.assertFalse(self.notes(b, 'late_arrival'))

    def test_disable_policy_suppresses_pending_and_resolves(self):
        self.enable(True)
        b = self.arrived(carrier_id=self.partner.id)
        self.monitor(b)
        self.schedule.write({'notification_internal': False, 'notification_external': False})
        self.monitor(b)
        self.process()
        self.assertFalse(any(self.notes(b).mapped('condition_active')))
        self.assertTrue(all(n.state == 'skipped' for n in self.notes(b)))

    def test_recipient_validation_and_owner_fallback(self):
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.schedule.write({'notification_owner_id': self.users['unauthorized'].id})
        other_user = self.users['operator']
        other_user.write({'company_id': self.company_b.id, 'company_ids': [Command.set(self.company_b.ids)]})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.schedule.write({'notification_owner_id': other_user.id})
        self.enable()
        self.schedule.write({'notification_owner_id': False, 'notification_manager_ids': [Command.set(self.users['manager'].ids)]})
        b = self.arrived(responsible_user_id=self.users['scheduler'].id)
        self.monitor(b)
        self.assertEqual(self.notes(b, 'excessive_waiting').recipient_user_id, self.users['scheduler'])

    def test_missing_recipient_safely_logged(self):
        self.schedule.write({'notification_internal': True, 'notification_external': True, 'notification_confirmed': True})
        b = self.arrived(responsible_user_id=False)
        self.monitor(b)
        self.process()
        self.assertEqual(self.notes(b, 'excessive_waiting').state, 'skipped')
        self.assertEqual(self.notes(b, 'confirmed').state, 'skipped')

    def test_external_allowlist_and_changed_address_rechecked(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        self.partner.email = 'changed@example.invalid'
        self.process()
        self.assertEqual(self.notes(b, 'confirmed').state, 'skipped')

    def test_dispatch_rechecks_stale_instructions(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        self.process()
        n = self.notes(b, 'confirmed')
        mail = n.mail_mail_id
        b.action_cancel('No vehicle')
        self.assertFalse(mail._dock_dispatch_allowed())
        self.assertEqual(mail.state, 'cancel')
        self.assertEqual(n.state, 'skipped')

    def test_mail_failure_not_sent_and_no_automatic_recreation(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        self.process()
        n = self.notes(b, 'confirmed')
        mail_id = n.mail_mail_id.id
        n.mail_mail_id.state = 'exception'
        self.process()
        self.process('2027-01-04 12:00:00')
        self.assertEqual(n.state, 'failed')
        self.assertEqual(n.mail_mail_id.id, mail_id)
        with self.assertRaises(ValidationError): self.as_user(n).action_retry_preparation()

    def test_sent_mail_evidence_and_uncertain_deletion(self):
        self.enable(True)
        b = self.booking(carrier_id=self.partner.id)
        self.process()
        n = self.notes(b, 'confirmed')
        n.mail_mail_id.state = 'sent'  # controlled transport outcome; no SMTP in tests
        self.process()
        self.assertEqual(n.state, 'completed')
        self.assertTrue(n.queued_datetime)

    def test_activity_creation_failure_has_no_orphan(self):
        self.enable()
        b = self.arrived()
        self.monitor(b)
        with patch.object(type(self.env['mail.activity']), 'create', side_effect=RuntimeError('activity fail')):
            self.process()
        n = self.notes(b, 'excessive_waiting')
        self.assertEqual(n.state, 'failed')
        self.assertFalse(n.mail_activity_id)
        self.process('2027-01-04 09:47:00')
        self.assertTrue(n.mail_activity_id)

    def test_settings_and_history_security_real_users(self):
        self.enable()
        b = self.arrived()
        self.monitor(b)
        n = self.notes(b, 'excessive_waiting')
        for role in ('scheduler', 'gate_operator', 'operator'):
            with self.assertRaises(AccessError): self.as_user(self.schedule, role).write({'notification_internal': False})
            self.as_user(n, role).read(['state'])
            with self.assertRaises(AccessError): self.as_user(n, role).action_retry_preparation()
        for role in ('scheduler', 'gate_operator', 'operator', 'manager', 'unauthorized'):
            with self.assertRaises(AccessError): self.as_user(self.N, role).create({'booking_id': b.id})
            with self.assertRaises(AccessError): self.as_user(n, role).write({'state': 'completed', 'recipient_email': 'bad@example.invalid'})
        with self.assertRaises(AccessError): self.as_user(n, 'unauthorized').read(['state'])
        with self.assertRaises(AccessError): self.as_user(n, companies=self.company_b.ids).read(['state'])

    def test_notification_sql_uniqueness(self):
        self.enable()
        b = self.arrived()
        self.monitor(b)
        n = self.notes(b, 'excessive_waiting')
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self.env.cr.execute('INSERT INTO gt_dock_notification (company_id,warehouse_id,booking_id,notification_type,channel,recipient_identity,episode_identity,deduplication_key,state,summary) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                [n.company_id.id, n.warehouse_id.id, n.booking_id.id, n.notification_type, n.channel, n.recipient_identity, n.episode_identity, n.deduplication_key, 'pending', 'duplicate'])

    def test_workspace_authority_bounds_and_roles(self):
        b = self.started()
        for role in ('scheduler', 'gate_operator', 'operator', 'manager'):
            w = self.workspace(role)
            with self.at('2027-01-04 10:25:00'): w.action_refresh()
            self.assertIn('Occupied', w.snapshot)
            self.assertIn('Overrun: 25.0 min', w.snapshot)
            self.assertEqual(w.last_refresh, fields.Datetime.to_datetime('2027-01-04 10:25:00'))
        with self.assertRaises(AccessError): self.workspace('unauthorized').action_refresh()
        w = self.workspace()
        w.end_datetime = w.start_datetime + timedelta(days=32)
        with self.assertRaises(ValidationError): w.action_refresh()
        w.end_datetime = w.start_datetime + timedelta(days=1)
        w.dock_id = self.other
        with self.assertRaises((AccessError, ValidationError)): w.action_refresh()
        w.dock_id = False
        w.company_id = self.company_b
        with self.assertRaises((AccessError, ValidationError)): w.action_refresh()
        self.assertEqual(b.state, 'in_progress')

    def test_workspace_empty_and_maintenance_and_pagination(self):
        self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00'))
        self.loading.active = False
        w = self.workspace()
        with self.at('2027-01-04 10:25:00'): w.action_refresh()
        for value in ('Maintenance blocked', 'Inactive', 'No records found'):
            self.assertIn(value, w.snapshot)
        # Current conditions must not follow a historical selected date range.
        w.start_datetime = '2027-01-03 09:00:00'
        w.end_datetime = '2027-01-03 11:00:00'
        with self.at('2027-01-04 10:25:00'): w.action_refresh()
        self.assertIn('Maintenance blocked', w.snapshot)
        w.page = 1
        with self.at('2027-01-04 10:25:00'): w.action_refresh()
        self.assertIn('No records found', w.snapshot)

    def test_workspace_html_is_escaped_and_failed_refresh_preserves_cutoff(self):
        self.both.name = '<script>alert(1)</script>'
        b = self.arrived()
        w = self.workspace()
        with self.at('2027-01-04 09:42:00'): w.action_refresh()
        cutoff = w.last_refresh
        self.assertNotIn('<script>', w.snapshot)
        w.page = -1
        with self.assertRaises(ValidationError): w.action_refresh()
        self.assertEqual(w.last_refresh, cutoff)
        occupant = self.started(dock=self.loading, operation_type='loading')
        self.env['ir.access'].create(dict(name='Workspace hidden occupant',
            model_id=self.env['ir.model']._get_id('gt.dock.booking'), operation='crud', domain="[('id','!=',%s)]" % occupant.id))
        hidden_workspace = self.workspace(dock_id=self.loading.id)
        with self.at('2027-01-04 10:25:00'): hidden_workspace.action_refresh()
        self.assertIn('Occupied', hidden_workspace.snapshot)
        self.assertNotIn(occupant.name, hidden_workspace.snapshot)

    def test_calendar_kanban_registry_and_direct_write_protection(self):
        b = self.booking()
        for role in ('scheduler', 'gate_operator', 'operator', 'manager'):
            Booking = self.as_user(b, role)
            for xmlid, kind in [('view_booking_calendar','calendar'), ('view_booking_kanban','kanban')]:
                result = Booking.get_views([(self.env.ref('gt_warehouse_dock_booking.'+xmlid).id, kind)])
                self.assertIn(kind, result['views'])
            for values in ({'planned_start': '2027-01-04 12:00:00'}, {'dock_id': self.loading.id}, {'state': 'arrived'}):
                with self.assertRaises((AccessError, ValidationError)): Booking.write(values)
        self.assertIn('BOTH', b.calendar_title)
        self.assertIn(b.name, b.calendar_title)

    def test_calendar_timezone_utc_overnight_dst_and_multiwarehouse(self):
        b = self.booking(start='2027-03-14 04:30:00', end='2027-03-14 07:30:00')
        utc = b.planned_start
        self.schedule.timezone = 'America/New_York'
        b.invalidate_recordset()
        self.assertIn('2027-03-13 23:30 EST', b.warehouse_local_interval)
        self.assertIn('2027-03-14 03:30 EDT', b.warehouse_local_interval)
        self.assertEqual(b.with_context(tz='Asia/Kolkata').display_timezone, 'Asia/Kolkata')
        self.assertEqual(b.planned_start, utc)
        other = self.booking(dock=self.other, confirm=False)
        self.assertEqual(other.with_context(tz='Asia/Kolkata').display_timezone, 'Asia/Kolkata')

    def test_monitor_never_changes_lifecycle_or_planning(self):
        self.enable()
        b = self.arrived()
        before = b.read(['state', 'planned_start', 'planned_end', 'actual_arrival', 'actual_operation_start'])
        with self.at('2027-01-04 10:25:00'):
            self.N._cron_monitor()
            self.N._cron_process()
        self.assertEqual(before, b.read(['state', 'planned_start', 'planned_end', 'actual_arrival', 'actual_operation_start']))

    def test_real_monitor_resolves_terminal_booking_and_archived_policy(self):
        self.enable()
        b = self.booking()
        self.monitor(b)
        self.process()
        n = self.notes(b, 'no_show_candidate')
        b.action_cancel('Cancelled before arrival')
        with self.at('2027-01-04 09:45:00'): self.N._cron_monitor()
        self.assertFalse(n.condition_active)
        self.assertTrue(n.resolved_datetime)

    def test_cross_company_recipient_email_and_activity_scope(self):
        self.enable(True)
        bad = self.env['res.partner'].create(dict(name='Other company', email='other@example.invalid', company_id=self.company_b.id))
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.schedule.write({'notification_partner_ids': [Command.set(bad.ids)]})
        b = self.arrived(carrier_id=self.partner.id)
        self.monitor(b)
        self.process()
        n = self.notes(b, 'excessive_waiting')
        activity = n.mail_activity_id
        for role in ('unauthorized', 'manager'):
            companies = self.company_b.ids if role == 'manager' else self.company_a.ids
            with self.assertRaises(AccessError): self.as_user(activity, role, companies).read(['note'])

    def test_recipient_change_pending_is_suppressed_without_reenrollment(self):
        self.enable()
        b = self.arrived()
        self.monitor(b)
        self.schedule.notification_owner_id = self.users['scheduler']
        self.process()
        n = self.notes(b, 'excessive_waiting')
        self.assertEqual(n.state, 'skipped')
        self.monitor(b)
        self.assertEqual(len(self.notes(b, 'excessive_waiting')), 1)

    def test_workspace_default_interval_has_exact_minute_precision(self):
        with self.at('2027-01-04 09:42:37'):
            w = self.as_user(self.env['gt.dock.workspace']).create(dict(company_id=self.company_a.id, warehouse_id=self.a1.id))
            w.action_refresh()
        self.assertEqual(w.start_datetime.second, 0)
        self.assertEqual(w.end_datetime.second, 0)
        self.assertTrue(w.last_refresh)
