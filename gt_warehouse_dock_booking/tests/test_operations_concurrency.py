import logging
import uuid
from unittest.mock import patch

import psycopg2
from odoo import api, fields, SUPERUSER_ID
from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install')
class TestOperationsConcurrency(TransactionCase):
    """Overlapping independent backend transactions and explicitly stale snapshots.

    Only disposable fixture/test transactions commit. Business methods never do.
    Whole-transaction retries are opened with new environments and checked again
    from a third committed-state observer, as in the verified Phase 2 harness.
    """

    def at(self, time):
        return patch.object(fields.Datetime, 'now', return_value=fields.Datetime.to_datetime('2027-01-04 '+time))

    @mute_logger('odoo.sql_db')
    def race(self, case):
        registry = self.env.registry
        ids = {}
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            wh = env['stock.warehouse'].create(dict(name='Operational race '+uuid.uuid4().hex[:8], code=uuid.uuid4().hex[:5]))
            company = wh.company_id.id
            docks = env['gt.dock.door'].create([dict(name='R'+str(i), code='R'+str(i), company_id=company, warehouse_id=wh.id) for i in range(2)])
            schedule = env['gt.dock.schedule'].create(dict(company_id=company, warehouse_id=wh.id, timezone='UTC'))
            env['gt.dock.schedule.line'].create(dict(schedule_id=schedule.id, weekday='0', opening_time=0, closing_time=24))
            def booking(dock, start, end):
                return env['gt.dock.booking'].create(dict(company_id=company, warehouse_id=wh.id, dock_id=dock.id,
                    vehicle_registration='RACE TRUCK', planned_start='2027-01-04 '+start, planned_end='2027-01-04 '+end))
            a = booking(docks[0], '09:00:00', '10:00:00')
            b = booking(docks[1] if case in ('different_docks','release_no_show','release_departure') else docks[0], '10:00:00', '11:00:00')
            if case.startswith('release_'):
                t = wh.in_type_id
                p = env['stock.picking'].create(dict(picking_type_id=t.id, location_id=t.default_location_src_id.id, location_dest_id=t.default_location_dest_id.id))
                env['gt.dock.booking.picking'].create([dict(booking_id=r.id,picking_id=p.id) for r in (a,b)])
            a.action_confirm()
            if not case.startswith('release_'): b.action_confirm()
            if case not in ('duplicate_arrival','arrival_cancel','arrival_no_show','release_no_show'):
                with self.at('09:00:00'): a.action_register_arrival()
            if case in ('same_dock','different_docks','completion_start','history_corrections','history_start'):
                with self.at('10:00:00'): b.action_register_arrival()
            if case in ('completion_start','duplicate_completion','duplicate_departure','release_departure','history_corrections','history_start'):
                with self.at('09:10:00'): a.action_start_operation()
            if case in ('duplicate_departure','release_departure','history_corrections','history_start'):
                with self.at('09:40:00'): a.action_complete_operation()
            if case == 'history_corrections':
                with self.at('10:20:00'): b.action_start_operation()
                with self.at('10:40:00'): b.action_complete_operation()
            if case in ('maintenance','maintenance_first'):
                block = env['gt.dock.block'].create(dict(name='Race maintenance', company_id=company, warehouse_id=wh.id,
                    dock_id=docks[0].id, start_datetime='2027-01-04 10:00:00', end_datetime='2027-01-04 11:00:00', active=False, reason='Race activation'))
                ids['block'] = block.id
            if case in ('maintenance','maintenance_first','deactivate','deactivate_first'):
                b.action_cancel('Remove planned reservation for race')
            ids.update(wh=wh.id, a=a.id, b=b.id, dock=docks[0].id)
            cr.commit()

        def operation(env, second=False):
            a,b = [env['gt.dock.booking'].browse(ids[k]) for k in ('a','b')]
            with self.at('11:00:00' if case == 'history_corrections' else '10:05:00'):
                if case in ('duplicate_arrival','arrival_cancel','arrival_no_show'):
                    if not second or case == 'duplicate_arrival': return a.action_register_arrival()
                    return a.action_cancel('Concurrent cancellation') if case == 'arrival_cancel' else a.action_no_show('Concurrent no-show')
                if case in ('same_dock','different_docks'): return (b if second else a).action_start_operation('Manager approved schedule exception')
                if case == 'completion_start': return b.action_start_operation() if second else a.action_complete_operation()
                if case in ('maintenance','maintenance_first'):
                    activate = second if case == 'maintenance' else not second
                    return env['gt.dock.block'].browse(ids['block']).write({'active':True}) if activate else a.action_start_operation()
                if case in ('deactivate','deactivate_first'):
                    deactivate = second if case == 'deactivate' else not second
                    return env['gt.dock.door'].browse(ids['dock']).write({'active':False}) if deactivate else a.action_start_operation()
                if case == 'duplicate_completion': return a.action_complete_operation()
                if case == 'duplicate_departure': return a.action_register_departure()
                if case == 'history_corrections':
                    target, values = (b, {'actual_operation_start':'2027-01-04 10:00:00'}) if second else (a, {'actual_operation_end':'2027-01-04 10:10:00'})
                    return target._apply_correction(values, 'Verified historical correction', target._correction_snapshot())
                if case == 'history_start':
                    return b.action_start_operation() if second else a._apply_correction({'actual_operation_end':'2027-01-04 10:00:00'}, 'Verified completion', a._correction_snapshot())
                if case.startswith('release_'):
                    if second: return b.action_confirm()
                    return a.action_no_show('No vehicle') if case == 'release_no_show' else a.action_register_departure()

        accepted = case in ('different_docks','completion_start','history_start','release_no_show','release_departure')
        try:
            with registry.cursor() as first, registry.cursor() as second:
                env_a, env_b = [api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[company]}) for cr in (first, second)]
                first.execute("SELECT pg_backend_pid(), current_setting('transaction_isolation')")
                pid_a, isolation = first.fetchone()
                second.execute('SELECT pg_backend_pid(), count(*) FROM gt_dock_booking')
                pid_b, _ = second.fetchone()
                self.assertNotEqual(pid_a, pid_b)
                self.assertEqual(isolation, 'repeatable read')
                operation(env_a)
                first.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure): operation(env_b, True)
                second.rollback()
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[company]})
                if accepted: operation(env, True)
                else:
                    with self.assertRaises(ValidationError), cr.savepoint(): operation(env, True)
                cr.commit()
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[company]})
                records = env['gt.dock.booking'].search([('warehouse_id','=',ids['wh'])])
                records._validate_actual_overlap()
                cr.execute("SELECT dock_id FROM gt_dock_booking WHERE warehouse_id=%s AND state='in_progress' GROUP BY dock_id HAVING count(*)>1", [ids['wh']])
                self.assertEqual(cr.fetchall(), [])
                cr.execute("SELECT count(*) FROM gt_dock_booking b JOIN gt_dock_door d ON b.dock_id=d.id WHERE b.warehouse_id=%s AND b.state='in_progress' AND NOT d.active", [ids['wh']])
                self.assertEqual(cr.fetchone()[0], 0)
                cr.execute("SELECT l.picking_id FROM gt_dock_booking_picking l JOIN gt_dock_booking b ON l.booking_id=b.id WHERE b.warehouse_id=%s AND b.state IN ('confirmed','arrived','in_progress','operation_completed') GROUP BY l.picking_id HAVING count(*)>1", [ids['wh']])
                self.assertEqual(cr.fetchall(), [])
                for kind in ('arrived','operation_started','operation_completed','departed','no_show'):
                    for b in records:
                        self.assertLessEqual(len(b.event_ids.filtered(lambda e:e.event_type==kind)), 1)
                if case in ('maintenance','maintenance_first'):
                    self.assertFalse(env['gt.dock.block'].browse(ids['block']).active and records.filtered(lambda b:b.state=='in_progress'))
                _logger.info('OP-RACE %s backends=%s/%s isolation=%s winner=committed stale=40001 retry=%s final=%s; committed occupancy/history/exclusivity invariants PASS',
                    case,pid_a,pid_b,isolation,'accepted' if accepted else 'business rejection',[(b.id,b.state) for b in records])
        finally:
            with registry.cursor() as cr:
                for table in ('gt_dock_event','gt_dock_booking_picking'):
                    cr.execute(f'DELETE FROM {table} WHERE booking_id IN (SELECT id FROM gt_dock_booking WHERE warehouse_id=%s)', [ids['wh']])
                for table in ('gt_dock_booking','gt_dock_block','gt_dock_door'):
                    cr.execute(f'DELETE FROM {table} WHERE warehouse_id=%s', [ids['wh']])
                cr.commit()

    def test_01_same_dock_starts(self): self.race('same_dock')
    def test_02_different_dock_starts(self): self.race('different_docks')
    def test_03_duplicate_arrival(self): self.race('duplicate_arrival')
    def test_04_arrival_cancellation(self): self.race('arrival_cancel')
    def test_05_arrival_no_show(self): self.race('arrival_no_show')
    def test_06_completion_another_start(self): self.race('completion_start')
    def test_07_start_maintenance(self): self.race('maintenance')
    def test_07b_maintenance_start(self): self.race('maintenance_first')
    def test_08_start_deactivation(self): self.race('deactivate')
    def test_08b_deactivation_start(self): self.race('deactivate_first')
    def test_09_duplicate_completion(self): self.race('duplicate_completion')
    def test_10_duplicate_departure(self): self.race('duplicate_departure')
    def test_11_historical_corrections(self): self.race('history_corrections')
    def test_12_historical_correction_start(self): self.race('history_start')
    def test_13_no_show_exclusivity_confirmation(self): self.race('release_no_show')
    def test_13b_departure_exclusivity_confirmation(self): self.race('release_departure')
