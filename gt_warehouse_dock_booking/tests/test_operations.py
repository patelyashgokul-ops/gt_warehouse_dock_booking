from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger
from psycopg2 import IntegrityError

from .common import DockCase
from ..models.operations import TIMES, CONTROLLED


@tagged('post_install', '-at_install')
class TestOperations(DockCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['gt.dock.schedule.line'].create([
            dict(schedule_id=cls.schedule.id, weekday=str(i), opening_time=0, closing_time=24) for i in range(7)])

    def at(self, value):
        return patch.object(fields.Datetime, 'now', return_value=fields.Datetime.to_datetime(value))

    def booking(self, dock=None, start='2027-01-04 09:00:00', end='2027-01-04 10:00:00', confirm=True, **extra):
        dock = dock or self.both
        b = self.env['gt.dock.booking'].create(dict(company_id=dock.company_id.id, warehouse_id=dock.warehouse_id.id,
            dock_id=dock.id, planned_start=start, planned_end=end, vehicle_registration='GJ 01 AA 1234', **extra))
        if confirm:
            b.action_confirm()
        return b

    def call(self, b, method, time='2027-01-04 09:00:00', role=None, *args):
        with self.at(time):
            return getattr(self.as_user(b, role) if role else b, method)(*args)

    def arrived(self, **kwargs):
        b = self.booking(**kwargs)
        self.call(b, 'action_register_arrival')
        return b

    def started(self, **kwargs):
        b = self.arrived(**kwargs)
        self.call(b, 'action_start_operation', '2027-01-04 09:10:00')
        return b

    def completed(self, **kwargs):
        b = self.started(**kwargs)
        self.call(b, 'action_complete_operation', '2027-01-04 10:20:00')
        return b

    def rejected(self, fn, error=(AccessError, ValidationError, IntegrityError, ValueError)):
        with self.assertRaises(error):
            fn()

    def metric(self, b, time='2027-01-04 10:30:00'):
        with self.at(time):
            return b.operational_metrics()[b.id]

    def correction(self, b, values, reason='Verified gate log', snapshot=None):
        with self.at('2027-01-05 12:00:00'):
            return b._apply_correction(values, reason, snapshot or b._correction_snapshot())

    def test_complete_lifecycle_actors_and_audit(self):
        b = self.booking(booking_type='walk_in')
        self.call(b, 'action_register_arrival', '2027-01-04 08:45:00', 'gate_operator')
        self.assertEqual(b.state, 'arrived')
        self.assertEqual(b.arrival_registered_by_id, self.users['gate_operator'])
        self.call(b, 'action_start_operation', '2027-01-04 09:10:00', 'operator')
        self.assertEqual(b.operation_started_by_id, self.users['operator'])
        self.call(b, 'action_complete_operation', '2027-01-04 10:20:00', 'operator')
        self.call(b, 'action_register_departure', '2027-01-04 10:35:00', 'gate_operator')
        self.assertEqual(b.state, 'departed')
        m = self.metric(b, '2027-01-04 10:35:00')
        for field, expected in dict(waiting_minutes=25, operation_duration_minutes=70,
                turnaround_minutes=110, arrival_delay_minutes=0, start_delay_minutes=10, overrun_minutes=20).items():
            self.assertEqual(m[field], expected, field)
        self.assertEqual(set(b.event_ids.mapped('event_type')),
            {'created', 'confirmed', 'arrived', 'operation_started', 'operation_completed', 'departed'})
        event = b.event_ids.filtered(lambda e: e.event_type == 'arrived')
        self.assertEqual(event.performed_by_id, self.users['gate_operator'])
        self.assertEqual(event.operational_snapshot['actual_arrival'], '2027-01-04 08:45:00')

    def test_live_final_and_missing_metrics(self):
        b = self.booking()
        m = self.metric(b)
        for key in ('waiting_minutes', 'operation_duration_minutes', 'turnaround_minutes', 'overrun_minutes', 'arrival_delay_minutes'):
            self.assertIsNone(m[key], key)
        self.call(b, 'action_register_arrival', '2027-01-04 08:45:00')
        m = self.metric(b, '2027-01-04 09:15:00')
        self.assertEqual(m['live_waiting_minutes'], 30)
        self.assertEqual(m['live_premises_minutes'], 30)
        self.assertTrue(m['is_excessive_waiting'])
        self.assertIsNone(m['operation_duration_minutes'])
        self.call(b, 'action_start_operation', '2027-01-04 09:20:00')
        m = self.metric(b, '2027-01-04 10:10:00')
        self.assertEqual(m['waiting_minutes'], 35)
        self.assertEqual(m['live_operation_minutes'], 50)
        self.assertEqual(m['live_overrun_minutes'], 10)
        self.assertFalse(m['is_excessive_waiting'])
        self.assertTrue(m['waiting_threshold_breached'])
        self.assertIsNone(m['turnaround_minutes'])

    def test_arrival_grace_boundaries_and_early_start(self):
        for minutes, late in [(-10, False), (14, False), (15, False), (16, True)]:
            with self.subTest(minutes=minutes), self.cr.savepoint():
                b = self.booking(dock=self.make_dock('GRACE'+str(minutes).replace('-', 'E')))
                now = datetime(2027, 1, 4, 9) + timedelta(minutes=minutes)
                self.call(b, 'action_register_arrival', now)
                m = self.metric(b, now)
                self.assertEqual(m['arrival_delay_minutes'], max(0, minutes))
                self.assertEqual(m['is_late_arrival'], late)
        b = self.booking()
        self.call(b, 'action_register_arrival', '2027-01-04 08:30:00')
        self.call(b, 'action_start_operation', '2027-01-04 08:40:00')
        self.assertEqual(self.metric(b)['start_delay_minutes'], 0)

    def test_no_show_boundaries_closure_release_and_history(self):
        b = self.booking()
        for now, expected in [('09:29:59', False), ('09:30:00', True), ('09:30:01', True)]:
            self.assertEqual(self.metric(b, '2027-01-04 '+now)['is_no_show_candidate'], expected)
        self.rejected(lambda: self.call(b, 'action_no_show', '2027-01-04 09:29:59', None, 'Absent'))
        self.rejected(lambda: self.call(b, 'action_no_show', '2027-01-04 09:30:00', 'gate_operator', 'Absent'))
        self.rejected(lambda: self.call(b, 'action_no_show', '2027-01-04 09:30:00', None, ' '))
        self.call(b, 'action_no_show', '2027-01-04 09:30:00', 'manager', 'Gate confirmed vehicle absent')
        self.assertEqual(b.state, 'no_show')
        self.assertEqual(b.no_show_by_id, self.users['manager'])
        self.assertEqual(b.effective_no_show_grace, 30)
        self.booking()
        self.rejected(lambda: self.call(b, 'action_register_arrival', '2027-01-04 10:00:00'))
        self.rejected(b.action_confirm)
        self.rejected(lambda: b.write({'notes': 'reopen'}))

    def test_late_arrival_remains_allowed_after_no_show_eligibility(self):
        b = self.booking()
        self.call(b, 'action_register_arrival', '2027-01-04 10:01:00')
        self.assertEqual(b.state, 'arrived')
        self.assertFalse(self.metric(b)['is_no_show_candidate'])
        self.rejected(lambda: self.call(b, 'action_no_show', '2027-01-04 11:00:00', None, 'Absent'))

    def test_waiting_and_overrun_boundaries(self):
        b = self.arrived()
        for now, expected in [('09:29:59', False), ('09:30:00', True), ('09:30:01', True)]:
            self.assertEqual(self.metric(b, '2027-01-04 '+now)['is_excessive_waiting'], expected)
        self.assertFalse(self.metric(b, '2027-01-04 11:00:00')['is_dock_overrun'])
        self.assertTrue(self.metric(b, '2027-01-04 11:00:00')['is_overdue_not_started'])
        self.call(b, 'action_start_operation', '2027-01-04 09:40:00')
        for now, expected in [('09:59:59', False), ('10:00:00', False), ('10:00:01', True)]:
            self.assertEqual(self.metric(b, '2027-01-04 '+now)['is_dock_overrun'], expected)
        self.call(b, 'action_complete_operation', '2027-01-04 10:20:00')
        self.assertEqual(self.metric(b)['overrun_minutes'], 20)
        self.assertFalse(self.metric(b)['is_dock_overrun'])

    def test_occupancy_release_and_unrelated_departure(self):
        a = self.started()
        b = self.booking(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00', operation_type='loading')
        self.call(b, 'action_register_arrival', '2027-01-04 10:01:00')
        self.assertTrue(self.metric(b)['dock_occupied'])
        self.assertEqual(self.metric(b)['occupying_booking_id'], a.id)
        self.rejected(lambda: self.call(b, 'action_start_operation', '2027-01-04 10:05:00', 'manager'))
        self.call(a, 'action_complete_operation', '2027-01-04 10:20:00')
        self.call(b, 'action_start_operation', '2027-01-04 10:20:00')
        self.call(a, 'action_register_departure', '2027-01-04 10:25:00')
        self.assertEqual(b.state, 'in_progress')
        self.assertEqual(self.metric(b)['occupying_booking_id'], b.id)
        self.rejected(lambda: self.booking())  # Departed retains historical planned slot.

    def test_different_docks_can_operate(self):
        a = self.started()
        b = self.started(dock=self.unloading)
        self.assertEqual((a.state, b.state), ('in_progress', 'in_progress'))

    def test_state_machine_skips_and_repeats(self):
        b = self.booking(confirm=False)
        for method in ('action_register_arrival', 'action_start_operation', 'action_complete_operation', 'action_register_departure'):
            self.rejected(lambda: self.call(b, method))
        b.action_confirm()
        for method in ('action_start_operation', 'action_complete_operation', 'action_register_departure'):
            self.rejected(lambda: self.call(b, method))
        self.call(b, 'action_register_arrival')
        self.rejected(lambda: b.action_cancel('Too late'))
        self.rejected(b.action_reschedule_wizard)
        self.rejected(b.action_confirm)
        for method, now in [('action_register_arrival', '09:00:00'), ('action_start_operation', '09:10:00'),
                ('action_complete_operation', '10:20:00'), ('action_register_departure', '10:30:00')]:
            if method != 'action_register_arrival':
                self.call(b, method, '2027-01-04 '+now)
            before = (tuple(b[k] for k in TIMES), len(b.event_ids))
            self.rejected(lambda: self.call(b, method, '2027-01-04 10:31:00'))
            self.assertEqual((tuple(b[k] for k in TIMES), len(b.event_ids)), before)
        self.rejected(lambda: b.write({'vehicle_registration': 'other'}))

    def test_all_role_action_permissions(self):
        for role in ('scheduler', 'gate_operator', 'operator', 'manager', 'unauthorized'):
            for method, prepare, permitted in [
                    ('action_register_arrival', 'confirmed', ('gate_operator', 'manager')),
                    ('action_start_operation', 'arrived', ('operator', 'manager')),
                    ('action_complete_operation', 'in_progress', ('operator', 'manager')),
                    ('action_register_departure', 'operation_completed', ('gate_operator', 'manager'))]:
                with self.subTest(role=role, method=method):
                    dock = self.make_dock('ROLE'+str(len(self.env['gt.dock.door'].search([]))))
                    b = self.booking(dock=dock)
                    if prepare != 'confirmed': self.call(b, 'action_register_arrival')
                    if prepare in ('in_progress', 'operation_completed'): self.call(b, 'action_start_operation')
                    if prepare == 'operation_completed': self.call(b, 'action_complete_operation')
                    if role in permitted:
                        self.call(b, method, role=role)
                    else:
                        self.rejected(lambda: self.call(b, method, role=role), AccessError)

    def test_controlled_orm_import_defaults_and_context(self):
        b = self.arrived()
        for key in CONTROLLED | {'state'}:
            value = b[key]
            if b._fields[key].type == 'many2one': value = value.id
            self.rejected(lambda: b.write({key: value}), AccessError)
            self.rejected(lambda: self.env['gt.dock.booking'].create(dict(warehouse_id=self.a1.id, **{key: value})), AccessError)
            self.rejected(lambda: self.env['gt.dock.booking'].with_context(**{'default_'+key: value}).create({'warehouse_id': self.a1.id}), AccessError)
        self.rejected(lambda: self.as_user(b, 'scheduler').with_context(sudo=True, bypass=True, dock_workflow=True).action_register_arrival(), AccessError)

    def test_corrections_valid_audit_metrics_and_stale_wizard(self):
        b = self.completed()
        original = {e.id: e.operational_snapshot for e in b.event_ids}
        wizard = self.as_user(self.env['gt.dock.correction.wizard'], 'manager').create({'booking_id': b.id})
        self.rejected(wizard.action_apply)
        wizard.write({'actual_arrival': '2027-01-04 08:45:00', 'reason': 'Verified gate log'})
        with self.at('2027-01-05 12:00:00'): wizard.action_apply()
        self.assertEqual(b.correction_count, 1)
        self.assertEqual(self.metric(b)['waiting_minutes'], 25)
        event = b.event_ids.filtered(lambda e: e.event_type == 'corrected')
        self.assertEqual(event.performed_by_id, self.users['manager'])
        self.assertEqual(event.details['before']['actual_arrival'], '2027-01-04 09:00:00')
        self.assertEqual(event.details['after']['actual_arrival'], '2027-01-04 08:45:00')
        for e in b.event_ids.filtered(lambda e: e.id in original): self.assertEqual(e.operational_snapshot, original[e.id])
        wizard.write({'reason': 'Second correction', 'actual_arrival': '2027-01-04 08:40:00'})
        self.rejected(wizard.action_apply)
        self.assertEqual(b.correction_count, 1)

    def test_correction_scope_and_timestamp_rejections(self):
        b = self.started()
        for values in [dict(actual_arrival=False), dict(actual_arrival='2027-01-04 09:11:00'),
                dict(actual_operation_end='2027-01-04 10:00:00'), dict(actual_operation_start='2028-01-04 09:00:00'),
                dict(state='departed'), dict(warehouse_id=self.a2.id), dict(company_id=self.company_b.id),
                dict(dock_id=self.loading.id), dict(planned_start='2027-01-04 08:00:00'), dict(operation_type='loading'),
                dict(vehicle_registration=' '), dict(name='FAKE')]:
            self.rejected(lambda: self.correction(b, values))
        self.rejected(lambda: self.correction(b, {'actual_arrival':'2027-01-04 08:30:00'}, reason=' '))
        self.rejected(lambda: self.as_user(self.env['gt.dock.correction.wizard'], 'operator').create({'booking_id': b.id}), AccessError)
        self.rejected(lambda: self.as_user(b, 'gate_operator')._apply_correction({}, 'Reason', b._correction_snapshot()), AccessError)
        self.assertEqual(b.correction_count, 0)

    def test_historical_correction_overlap_open_interval_and_adjacency(self):
        a = self.completed()
        b = self.booking(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00')
        self.call(b, 'action_register_arrival', '2027-01-04 10:15:00')
        self.call(b, 'action_start_operation', '2027-01-04 10:20:00')
        self.rejected(lambda: self.correction(a, {'actual_operation_end':'2027-01-04 10:30:00'}))
        self.rejected(lambda: self.correction(b, {'actual_operation_start':'2027-01-04 10:19:00'}))
        self.correction(a, {'actual_operation_end':'2027-01-04 10:19:00'})
        self.correction(a, {'actual_operation_end':'2027-01-04 10:20:00'})
        self.assertEqual(self.metric(a)['operation_duration_minutes'], 70)
        self.call(b, 'action_complete_operation', '2027-01-04 10:40:00')
        self.correction(b, dict(actual_arrival='2027-01-04 09:45:00',
            actual_operation_start='2027-01-04 09:50:00', actual_operation_end='2027-01-04 09:50:00'))
        # An empty half-open interval must not block a real historical interval.
        self.correction(a, {'actual_operation_end':'2027-01-04 10:21:00'})

    def test_zero_duration_and_utc_overnight_dst(self):
        b = self.arrived(start='2027-01-04 23:00:00', end='2027-01-05 02:00:00')
        self.correction(b, {'actual_arrival':'2027-01-04 23:50:00'})
        self.call(b, 'action_start_operation', '2027-01-04 23:50:00')
        self.call(b, 'action_complete_operation', '2027-01-05 01:00:00')
        self.call(b, 'action_register_departure', '2027-01-05 01:20:00')
        self.assertEqual(self.metric(b)['operation_duration_minutes'], 70)
        self.assertEqual(self.metric(b)['turnaround_minutes'], 90)
        self.correction(b, {'actual_operation_start':b.actual_arrival, 'actual_operation_end':b.actual_arrival,
            'actual_departure':b.actual_arrival})
        self.assertEqual(self.metric(b)['operation_duration_minutes'], 0)
        self.assertEqual(self.metric(b)['turnaround_minutes'], 0)
        # Physical elapsed UTC does not jump across DST or midnight.
        self.schedule.write({'timezone':'America/New_York'})
        with self.at('2027-11-08 12:00:00'):
            b._apply_correction(dict(actual_arrival='2027-11-07 05:30:00', actual_operation_start='2027-11-07 05:30:00',
                actual_operation_end='2027-11-07 06:30:00', actual_departure='2027-11-07 06:30:00'), 'DST gate evidence', b._correction_snapshot())
        self.assertEqual(self.metric(b)['operation_duration_minutes'], 60)
        self.assertEqual(self.schedule.warehouse_local_datetime(b.actual_operation_start).hour, 1)
        self.assertEqual(self.schedule.warehouse_local_datetime(b.actual_operation_end).hour, 1)

    def test_immutable_event_access(self):
        b = self.started()
        for role in ('scheduler', 'gate_operator', 'operator', 'manager'):
            events = self.as_user(b.event_ids, role)
            self.rejected(lambda: events.write({'reason':'rewrite'}), AccessError)
            self.rejected(events.unlink, AccessError)
            self.rejected(lambda: self.as_user(self.env['gt.dock.event'], role).create({'booking_id':b.id}), AccessError)

    def test_multicompany_actions_lookups_events_and_wizards(self):
        b = self.booking()
        self.call(b, 'action_register_arrival')
        for role in ('gate_operator', 'operator', 'manager'):
            hidden = self.as_user(b, role, [self.company_b.id])
            self.rejected(hidden.operational_metrics, AccessError)
            self.rejected(hidden.action_start_operation, AccessError)
            self.rejected(hidden.action_correction_wizard, AccessError)
            self.rejected(lambda: self.as_user(b.event_ids, role, [self.company_b.id]).read(['event_type']), AccessError)
            self.rejected(lambda: self.as_user(self.both, role, [self.company_b.id]).read(['current_booking_id']), AccessError)
        self.assertEqual(self.as_user(self.env['gt.dock.booking'], 'manager', [self.company_b.id]).search([('is_no_show_candidate','=',True)]).ids, [])

    def test_exception_start_authorization_hard_invariants(self):
        a = self.arrived()
        b = self.booking(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00')
        self.rejected(lambda: self.call(a, 'action_start_operation', '2027-01-04 10:05:00', 'operator'), AccessError)
        self.rejected(lambda: self.call(a, 'action_start_operation', '2027-01-04 10:05:00', 'manager'))
        self.call(a, 'action_start_operation', '2027-01-04 10:05:00', 'manager', 'Current vehicle cleared for delayed unload')
        self.assertEqual(a.start_exception_codes, ['another_planned_slot'])
        self.assertEqual(len(a.event_ids.filtered(lambda e:e.event_type=='operational_start_authorized')), 1)
        self.call(b, 'action_register_arrival', '2027-01-04 10:05:00')
        self.rejected(lambda: self.call(b, 'action_start_operation', '2027-01-04 10:06:00', 'manager', 'Override'))

    def test_outside_hours_authorization(self):
        self.schedule.line_ids.write({'closing_time':18})
        b = self.arrived()
        self.rejected(lambda: self.call(b, 'action_start_operation', '2027-01-04 19:00:00', 'operator'), AccessError)
        self.call(b, 'action_start_operation', '2027-01-04 19:00:00', 'manager', 'Approved late unloading')
        self.assertIn('outside_working_hours', b.start_exception_codes)

    def test_occupied_configuration_guards_and_effective_maintenance(self):
        b = self.started()
        with self.at('2027-01-04 10:10:00'):
            for vals in ({'active':False}, {'operation_type':'loading'}, {'location_id':self.a1.lot_stock_id.id}):
                self.rejected(lambda: self.both.write(vals))
            self.rejected(lambda: self.a1.write({'active':False}))
            self.rejected(lambda: self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 10:00:00', end='2027-01-04 12:00:00')))
        block = self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 11:00:00', end='2027-01-04 12:00:00'))
        m = self.metric(b, '2027-01-04 11:01:00')
        self.assertIn('effective_maintenance_conflict', m['exception_codes'])
        self.assertEqual(b.state, 'in_progress')
        self.call(b, 'action_complete_operation', '2027-01-04 11:10:00')
        c = self.booking(start='2027-01-04 12:00:00', end='2027-01-04 13:00:00')
        self.call(c, 'action_register_arrival', '2027-01-04 11:10:00')
        self.rejected(lambda: self.call(c, 'action_start_operation', '2027-01-04 11:11:00', 'manager', 'Reason'))

    def test_frozen_policies_and_readonly_detection(self):
        b = self.arrived()
        self.schedule.write({'late_arrival_grace_minutes':100, 'no_show_grace_minutes':100, 'waiting_alert_minutes':100})
        self.assertEqual(b.effective_waiting_threshold, 30)
        count = len(b.event_ids)
        for _ in range(3):
            m = self.metric(b)
            self.assertTrue(m['is_excessive_waiting'])
            self.assertEqual(m['exception_identities'], self.metric(b)['exception_identities'])
        self.assertEqual(len(b.event_ids), count)

    def test_live_search_filters_and_batch_cutoff(self):
        a = self.booking()
        b = self.arrived(dock=self.unloading)
        with self.at('2027-01-04 09:30:00'):
            Booking = self.as_user(self.env['gt.dock.booking'], 'manager')
            self.assertIn(a, Booking.search([('is_no_show_candidate','=',True)]))
            self.assertIn(b, Booking.search([('is_excessive_waiting','=',True)]))
            self.assertNotIn(a, Booking.search([('is_excessive_waiting','=',True)]))
            self.assertIn(a, Booking.search([('has_operational_exception','=',True)]))
            self.assertNotIn(a, Booking.search([('is_no_show_candidate','=',False)]))
            values = (a | b).operational_metrics()
            self.assertEqual(values[a.id]['cutoff'], values[b.id]['cutoff'])
        self.call(b, 'action_start_operation', '2027-01-04 09:40:00')
        with self.at('2027-01-04 10:10:00'):
            self.assertIn(b, self.env['gt.dock.booking'].search([('is_dock_overrun','=',True)]))
            self.assertIn(a, self.env['gt.dock.booking'].search([('is_overdue_not_started','=',True)]))
        self.call(a, 'action_register_arrival', '2027-01-04 10:15:00')
        self.assertIn(a, self.env['gt.dock.booking'].search([('is_late_arrival','=',True)]))

    def test_mixed_batch_atomicity(self):
        a = self.booking()
        b = self.booking(dock=self.unloading)
        self.call(b, 'action_register_arrival')
        self.rejected(lambda: self.call(a | b, 'action_register_arrival'))
        self.assertEqual(a.state, 'confirmed')
        self.assertFalse(a.actual_arrival)
        self.assertFalse(a.event_ids.filtered(lambda e:e.event_type=='arrived'))

    def test_operational_failure_rollback(self):
        b = self.booking()
        for method, time in [('action_register_arrival','09:00:00'), ('action_start_operation','09:10:00'),
                ('action_complete_operation','10:20:00'), ('action_register_departure','10:30:00')]:
            old = (b.state, tuple(b[k] for k in TIMES), len(b.event_ids))
            with patch.object(type(b), '_operation_event', side_effect=RuntimeError('controlled test failure')):
                self.rejected(lambda: self.call(b, method, '2027-01-04 '+time), RuntimeError)
            self.assertEqual((b.state, tuple(b[k] for k in TIMES), len(b.event_ids)), old)
            self.call(b, method, '2027-01-04 '+time)
        count = len(b.event_ids)
        with patch.object(type(b), '_event', side_effect=RuntimeError('audit failure')):
            self.rejected(lambda: self.correction(b, {'actual_arrival':'2027-01-04 08:45:00'}), RuntimeError)
        self.assertEqual(b.actual_arrival, datetime(2027,1,4,9))
        self.assertEqual(b.correction_count, 0)
        self.assertEqual(len(b.event_ids), count)

    def test_no_show_failure_rollback(self):
        b = self.booking()
        with patch.object(type(b), '_event', side_effect=RuntimeError('audit failure')):
            self.rejected(lambda: self.call(b, 'action_no_show', '2027-01-04 10:30:00', None, 'Absent'), RuntimeError)
        self.assertEqual(b.state, 'confirmed')
        self.assertFalse(b.no_show_datetime)
        self.rejected(lambda: self.booking())

    def picking(self):
        t = self.a1.in_type_id
        return self.env['stock.picking'].create(dict(picking_type_id=t.id,
            location_id=t.default_location_src_id.id, location_dest_id=t.default_location_dest_id.id))

    def linked(self):
        p = self.picking()
        b = self.booking(confirm=False)
        self.env['gt.dock.booking.picking'].create(dict(booking_id=b.id, picking_id=p.id))
        b.action_confirm()
        return b, p

    def test_stock_cancel_acknowledgment_exact_issue_and_access(self):
        b, p = self.linked()
        p.action_cancel()
        self.call(b, 'action_register_arrival', role='gate_operator')
        self.rejected(lambda: self.call(b, 'action_start_operation', '2027-01-04 09:10:00'))
        self.rejected(lambda: self.as_user(b, 'manager').action_acknowledge_picking(p.id, 'Reason'), AccessError)
        self.rejected(lambda: b.action_acknowledge_picking(p.id, ' '))
        with patch.object(type(b), '_event', side_effect=RuntimeError('ack audit failure')):
            self.rejected(lambda: b.action_acknowledge_picking(p.id, 'Physical unload still needed'), RuntimeError)
        self.assertFalse(b.picking_acknowledgments)
        b.action_acknowledge_picking(p.id, 'Physical unload still needed')
        count = len(b.event_ids)
        b.action_acknowledge_picking(p.id, 'Duplicate')
        self.assertEqual(len(b.event_ids), count)
        self.call(b, 'action_start_operation', '2027-01-04 09:10:00')
        self.assertEqual(p.state, 'cancel')
        self.call(b, 'action_complete_operation', '2027-01-04 10:20:00', 'operator')
        self.call(b, 'action_register_departure', '2027-01-04 10:30:00', 'gate_operator')
        self.assertEqual(b.picking_link_ids.picking_id, p)

    def test_stock_exclusivity_through_completion_release_departure(self):
        a, p = self.linked()
        b = self.booking(dock=self.unloading, confirm=False)
        self.env['gt.dock.booking.picking'].create(dict(booking_id=b.id, picking_id=p.id))
        for method, time in [('action_register_arrival','09:00:00'), ('action_start_operation','09:10:00'), ('action_complete_operation','10:20:00')]:
            self.call(a, method, '2027-01-04 '+time)
            self.rejected(b.action_confirm)
        self.call(a, 'action_register_departure', '2027-01-04 10:30:00')
        b.action_confirm()
        self.assertEqual(a.picking_link_ids.picking_id, p)

    def test_stock_completion_preserves_occupancy_and_stock_snapshot(self):
        b, p = self.linked()
        before = (p.state, p.scheduled_date, p.move_ids.ids, self.env['stock.quant'].search_count([]))
        self.call(b, 'action_register_arrival')
        self.call(b, 'action_start_operation', '2027-01-04 09:10:00')
        self.assertEqual((p.state, p.scheduled_date, p.move_ids.ids, self.env['stock.quant'].search_count([])), before)
        p.write({'state':'done'})
        self.assertEqual(b.state, 'in_progress')
        self.assertFalse(b.picking_issue)
        self.call(b, 'action_complete_operation', '2027-01-04 10:20:00')
        self.call(b, 'action_register_departure', '2027-01-04 10:30:00')
        self.assertEqual(p.state, 'done')
        self.assertEqual(p.scheduled_date, before[1])

    def test_no_show_picking_release(self):
        a, p = self.linked()
        b = self.booking(dock=self.unloading, confirm=False)
        self.env['gt.dock.booking.picking'].create(dict(booking_id=b.id, picking_id=p.id))
        self.rejected(b.action_confirm)
        self.call(a, 'action_no_show', '2027-01-04 09:30:00', None, 'Vehicle absent')
        b.action_confirm()
        self.assertEqual(a.picking_link_ids.picking_id, p)

    def test_real_inventory_validation_during_occupancy(self):
        product = self.env['product.product'].create({'name':'Operational stock integrity', 'is_storable':True})
        p = self.picking()
        move = self.env['stock.move'].create(dict(product_id=product.id, product_uom_qty=5,
            uom_id=product.uom_id.id, picking_id=p.id, location_id=p.location_id.id, location_dest_id=p.location_dest_id.id))
        p.action_confirm()
        b = self.booking(confirm=False)
        self.env['gt.dock.booking.picking'].create(dict(booking_id=b.id, picking_id=p.id))
        b.action_confirm()

        def snapshot():
            return (p.state, p.scheduled_date, move.state, move.product_uom_qty, move.quantity,
                self.env['stock.quant'].search([('product_id','=',product.id)]).read(['location_id','quantity','reserved_quantity']))

        before = snapshot()
        self.call(b, 'action_register_arrival')
        self.call(b, 'action_start_operation', '2027-01-04 09:10:00')
        self.assertEqual(snapshot(), before)
        move.quantity = 5
        p.button_validate()
        self.assertEqual(p.state, 'done')
        self.assertEqual(b.state, 'in_progress')
        self.assertEqual(self.env['stock.quant']._get_available_quantity(product, p.location_dest_id), 5)
        after_stock = snapshot()
        self.call(b, 'action_complete_operation', '2027-01-04 10:20:00')
        self.call(b, 'action_register_departure', '2027-01-04 10:30:00')
        self.correction(b, {'actual_arrival':'2027-01-04 08:45:00'})
        self.assertEqual(snapshot(), after_stock)

    def test_failure_after_event_insert_and_after_occupancy_state_write(self):
        b = self.booking()
        event_type = type(self.env['gt.dock.event'])
        original_event = event_type._record_event

        def fail_after_insert(events, values):
            original_event(events, values)
            raise RuntimeError('test failure after event insertion')

        with patch.object(event_type, '_record_event', fail_after_insert):
            self.rejected(lambda: self.call(b, 'action_register_arrival'), RuntimeError)
        self.assertEqual(b.state, 'confirmed')
        self.assertEqual(len(b.event_ids), 2)
        self.call(b, 'action_register_arrival')
        original_write = type(b)._operational_write

        def fail_after_write(records, values):
            original_write(records, values)
            raise RuntimeError('test failure after state-derived occupancy/exclusivity mutation')

        for method, time, expected in [('action_start_operation','09:10:00','arrived'),
                ('action_complete_operation','10:20:00','in_progress'), ('action_register_departure','10:30:00','operation_completed')]:
            with patch.object(type(b), '_operational_write', fail_after_write):
                self.rejected(lambda: self.call(b, method, '2027-01-04 '+time), RuntimeError)
            self.assertEqual(b.state, expected)
            self.call(b, method, '2027-01-04 '+time)

    def test_manager_with_inventory_access_can_acknowledge(self):
        b, p = self.linked()
        p.action_cancel()
        manager = self.users['manager']
        manager.group_ids = [Command.link(self.env.ref('stock.group_stock_user').id)]
        self.as_user(b, 'manager').action_acknowledge_picking(p.id, 'Gate confirms physical unloading remains necessary')
        event = b.event_ids.filtered(lambda e:e.event_type=='exception_acknowledged')
        self.assertEqual(event.performed_by_id, manager)
        self.call(b, 'action_register_arrival', role='gate_operator')
        self.call(b, 'action_start_operation', '2027-01-04 09:10:00', 'manager')

    def test_cached_metrics_update_on_lifecycle_mutation(self):
        b = self.booking()
        with self.at('2027-01-04 09:00:00'):
            self.assertFalse(b.is_late_arrival)
            b.action_register_arrival()
        with self.at('2027-01-04 09:10:00'):
            self.assertEqual(b.waiting_minutes, 0)  # ORM Float uses False; UI hides unavailable values.
            b.action_start_operation()
            self.assertEqual(b.waiting_minutes, 10)

    def test_wizard_snapshot_tampering_rejected(self):
        b = self.arrived()
        Wizard = self.as_user(self.env['gt.dock.correction.wizard'], 'manager')
        self.rejected(lambda: Wizard.create({'booking_id':b.id, 'original_snapshot':'forged'}), AccessError)
        self.rejected(lambda: Wizard.with_context(default_original_snapshot='forged').create({'booking_id':b.id}), AccessError)
        wizard = Wizard.create({'booking_id':b.id})
        self.rejected(lambda: wizard.write({'booking_id':b.id}), AccessError)
        self.rejected(lambda: wizard.write({'original_snapshot':'forged'}), AccessError)
        for role in ('scheduler','gate_operator','operator','unauthorized'):
            self.rejected(lambda: self.as_user(self.env['gt.dock.operation.wizard'], role).create({'booking_id':b.id,'operation':'no_show'}), AccessError)

    def test_start_revalidates_expired_slot_configuration(self):
        b = self.arrived()
        with self.at('2027-01-04 10:05:00'):
            self.both.write({'active':False})
            self.rejected(lambda: b.action_start_operation('Manager reason'))
            self.both.write({'active':True, 'operation_type':'loading'})
            self.rejected(lambda: b.action_start_operation('Manager reason'))
            self.both.write({'operation_type':'both'})
            self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00'))
            self.rejected(lambda: b.action_start_operation('Manager reason'))
        self.assertEqual(b.state, 'arrived')

    def test_hidden_occupant_exposes_only_generic_unavailability(self):
        a = self.started()
        b = self.arrived(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00')
        self.env['ir.access'].create(dict(name='Restricted occupying appointment',
            model_id=self.env['ir.model']._get_id('gt.dock.booking'), operation='crud', domain="[('id','!=',%s)]" % a.id))
        visible_b = self.as_user(b, 'manager')
        m = self.metric(visible_b)
        self.assertTrue(m['dock_occupied'])
        self.assertFalse(m['occupying_booking_id'])
        door = self.as_user(self.both, 'manager')
        self.assertTrue(door.is_occupied)
        self.assertFalse(door.current_booking_id)
        self.rejected(lambda: self.call(b, 'action_start_operation', '2027-01-04 10:05:00', 'manager'))

    @mute_logger('odoo.sql_db')
    def test_database_occupancy_and_chronology_backstops(self):
        a = self.started()
        b = self.arrived(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00')
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            self.cr.execute("UPDATE gt_dock_booking SET state='in_progress', actual_operation_start=actual_arrival WHERE id=%s", [b.id])
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            self.cr.execute("UPDATE gt_dock_booking SET actual_operation_start=actual_arrival - interval '1 minute' WHERE id=%s", [a.id])
