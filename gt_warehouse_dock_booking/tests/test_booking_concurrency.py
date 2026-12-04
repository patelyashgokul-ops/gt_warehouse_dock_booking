import logging
import uuid
from unittest.mock import patch

import psycopg2
from odoo import api, SUPERUSER_ID
from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger


_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install')
class TestBookingConcurrency(TransactionCase):
    """Two independent backends, explicitly established old snapshots, full retry.

    Fixtures alone commit; business methods never commit. Each case asserts final
    committed invariants, including when the contender must retry successfully.
    """

    @mute_logger('odoo.sql_db')
    def race(self, case):
        registry = self.env.registry
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            wh = env['stock.warehouse'].create(dict(name='Race '+uuid.uuid4().hex[:8], code=uuid.uuid4().hex[:5]))
            company = wh.company_id.id
            doors = env['gt.dock.door'].create([dict(name='Race D'+str(i),code='RACE'+str(i),warehouse_id=wh.id,company_id=company) for i in range(2)])
            schedule = env['gt.dock.schedule'].create(dict(warehouse_id=wh.id,company_id=company,timezone='UTC'))
            line = env['gt.dock.schedule.line'].create(dict(schedule_id=schedule.id,weekday='0',opening_time=8,closing_time=18))
            def booking(dock, start, end):
                return env['gt.dock.booking'].create(dict(warehouse_id=wh.id, company_id=company, dock_id=dock.id,
                    vehicle_registration='RACE TRUCK', planned_start='2027-01-04 '+start+':00', planned_end='2027-01-04 '+end+':00'))
            a = booking(doors[0], '09:00','10:00')
            b = booking(doors[1] if case in ('different_docks','same_picking') else doors[0],
                        '10:00' if case == 'adjacent' else '09:30', '11:00' if case == 'adjacent' else '10:30')
            c = booking(doors[0],'12:00','13:00')
            if case in ('confirm_reschedule','reschedule_reschedule'):
                b.write(dict(planned_start='2027-01-04 11:00:00',planned_end='2027-01-04 12:00:00'))
                b.action_confirm()
            if case == 'reschedule_reschedule':
                c.action_confirm()
            if case == 'cancel_confirm':
                a.action_confirm()
            if case == 'same_picking':
                t = wh.in_type_id
                p = env['stock.picking'].create(dict(picking_type_id=t.id,location_id=t.default_location_src_id.id,location_dest_id=t.default_location_dest_id.id))
                env['gt.dock.booking.picking'].create([dict(booking_id=r.id,picking_id=p.id) for r in (a,b)])
            ids = dict(wh=wh.id,a=a.id,b=b.id,c=c.id,dock=doors[0].id,line=line.id)
            cr.commit()

        def operation(env, second=False):
            Booking = env['gt.dock.booking']
            a,b,c = [Booking.browse(ids[k]) for k in ('a','b','c')]
            if not second:
                if case == 'cancel_confirm':
                    return a.action_cancel('Concurrent release')
                if case == 'reschedule_reschedule':
                    return b._reschedule(b.dock_id, '2027-01-04 09:00:00','2027-01-04 10:00:00','Concurrent move',
                        (b.dock_id.id,b.planned_start,b.planned_end,b.reschedule_count))
                return a.action_confirm()
            if case in ('confirm_reschedule','reschedule_reschedule'):
                target = c if case == 'reschedule_reschedule' else b
                return target._reschedule(target.dock_id,'2027-01-04 09:30:00','2027-01-04 10:30:00','Concurrent move',
                    (target.dock_id.id,target.planned_start,target.planned_end,target.reschedule_count))
            if case == 'maintenance':
                return env['gt.dock.block'].create(dict(name='Race maintenance', warehouse_id=ids['wh'], company_id=company,
                    dock_id=ids['dock'],start_datetime='2027-01-04 09:30:00',end_datetime='2027-01-04 10:30:00', reason='Concurrency test'))
            if case == 'schedule':
                return env['gt.dock.schedule.line'].browse(ids['line']).write({'opening_time':10})
            if case == 'deactivate':
                return env['gt.dock.door'].browse(ids['dock']).write({'active':False})
            return b.action_confirm()

        try:
            with registry.cursor() as first, registry.cursor() as second:
                context = {'allowed_company_ids':[company]}
                winner = api.Environment(first, SUPERUSER_ID, context)
                contender = api.Environment(second, SUPERUSER_ID, context)
                first.execute("SELECT pg_backend_pid(), current_setting('transaction_isolation')")
                pid_a, isolation = first.fetchone()
                second.execute('SELECT pg_backend_pid(), count(*) FROM gt_dock_booking')
                pid_b, _ = second.fetchone()
                self.assertNotEqual(pid_a,pid_b)
                self.assertEqual(isolation,'repeatable read')
                operation(winner)
                first.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    operation(contender,True)
                second.rollback()
            accepted = case in ('adjacent','different_docks','cancel_confirm')
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[company]})
                if accepted:
                    operation(env,True)
                else:
                    with self.assertRaises(ValidationError), cr.savepoint():
                        operation(env,True)
                cr.commit()
            # Re-open once more: assertions concern committed database state.
            with registry.cursor() as cr:
                cr.execute('''SELECT count(*) FROM gt_dock_booking a JOIN gt_dock_booking b
                    ON a.id < b.id AND a.dock_id=b.dock_id AND a.state='confirmed' AND b.state='confirmed'
                    AND a.planned_start < b.planned_end AND a.planned_end > b.planned_start
                    WHERE a.warehouse_id=%s''',[ids['wh']])
                self.assertEqual(cr.fetchone()[0],0)
                cr.execute('''SELECT picking_id FROM gt_dock_booking_picking l JOIN gt_dock_booking b ON l.booking_id=b.id
                    WHERE b.warehouse_id=%s AND b.state='confirmed' GROUP BY picking_id HAVING count(*) > 1''',[ids['wh']])
                self.assertEqual(cr.fetchall(),[])
                env = api.Environment(cr,SUPERUSER_ID,{'allowed_company_ids':[company]})
                for booking in env['gt.dock.booking'].search([('warehouse_id','=',ids['wh']),('state','=','confirmed')]):
                    booking._validate_slot(booking.dock_id,booking.planned_start,booking.planned_end)
                cr.execute('''SELECT count(*) FROM gt_dock_booking b JOIN gt_dock_door d ON b.dock_id=d.id
                    WHERE b.warehouse_id=%s AND b.state='confirmed' AND NOT d.active''',[ids['wh']])
                self.assertEqual(cr.fetchone()[0],0)
                cr.execute("SELECT state, count(*) FROM gt_dock_booking WHERE warehouse_id=%s GROUP BY state ORDER BY state",[ids['wh']])
                final = cr.fetchall()
                _logger.info('RACE %s: backends=%s/%s isolation=%s; winner committed; stale contender=40001; whole-transaction retry=%s; final=%s; no overlap/inactive reservation',case,pid_a,pid_b,isolation,'accepted' if accepted else 'business rejection',final)
        finally:
            with registry.cursor() as cr:
                for table in ('gt_dock_event','gt_dock_booking_picking'):
                    cr.execute(f'DELETE FROM {table} WHERE booking_id IN (SELECT id FROM gt_dock_booking WHERE warehouse_id=%s)',[ids['wh']])
                cr.execute('DELETE FROM gt_dock_booking WHERE warehouse_id=%s',[ids['wh']])
                cr.execute('DELETE FROM gt_dock_block WHERE warehouse_id=%s',[ids['wh']])
                cr.execute('DELETE FROM gt_dock_door WHERE warehouse_id=%s',[ids['wh']])
                cr.commit()

    def test_01_overlapping_confirmations(self):
        self.race('overlap')

    def test_02_adjacent_confirmations(self):
        self.race('adjacent')

    def test_03_different_docks(self):
        self.race('different_docks')

    def test_04_confirmation_reschedule(self):
        self.race('confirm_reschedule')

    def test_05_two_reschedules(self):
        self.race('reschedule_reschedule')

    def test_06_confirmation_maintenance(self):
        self.race('maintenance')

    def test_07_confirmation_schedule(self):
        self.race('schedule')

    def test_08_confirmation_deactivation(self):
        self.race('deactivate')

    def test_09_picking_exclusivity(self):
        self.race('same_picking')

    def test_10_cancellation_confirmation(self):
        self.race('cancel_confirm')

    @mute_logger('odoo.sql_db')
    def test_11_duplicate_references_independent_transactions(self):
        registry = self.env.registry
        ids = []
        with registry.cursor() as cr:
            env = api.Environment(cr,SUPERUSER_ID,{})
            wh = env['stock.warehouse'].create(dict(name='Reference race '+uuid.uuid4().hex[:6], code=uuid.uuid4().hex[:5]))
            wh_id,company = wh.id,wh.company_id.id
            cr.commit()
        try:
            with registry.cursor() as first, registry.cursor() as second:
                a,b = [api.Environment(c,SUPERUSER_ID,{'allowed_company_ids':[company]}) for c in (first,second)]
                second.execute('SELECT count(*) FROM gt_dock_booking')
                reference = 'RACE/'+uuid.uuid4().hex
                with patch.object(type(a['ir.sequence']), 'next_by_code', return_value=reference):
                    booking = a['gt.dock.booking'].create(dict(warehouse_id=wh_id,company_id=company))
                    ids.append(booking.id)
                    first.commit()
                    with self.assertRaises(psycopg2.IntegrityError):
                        b['gt.dock.booking'].create(dict(warehouse_id=wh_id,company_id=company))
                    second.rollback()
            with registry.cursor() as cr:
                env = api.Environment(cr,SUPERUSER_ID,{'allowed_company_ids':[company]})
                c = env['gt.dock.booking'].create(dict(warehouse_id=wh_id,company_id=company))
                ids.append(c.id)
                self.assertNotEqual(c.name,reference)
                cr.commit()
                cr.execute('SELECT count(*),count(DISTINCT name) FROM gt_dock_booking WHERE warehouse_id=%s',[wh_id])
                self.assertEqual(cr.fetchone(),(2,2))
                _logger.info('RACE references: independent snapshots; forced duplicate rejected by SQL uniqueness; legitimate sequence retry accepted; committed=2 distinct=2')
        finally:
            with registry.cursor() as cr:
                cr.execute('DELETE FROM gt_dock_event WHERE booking_id IN (SELECT id FROM gt_dock_booking WHERE warehouse_id=%s)',[wh_id])
                cr.execute('DELETE FROM gt_dock_booking WHERE warehouse_id=%s',[wh_id])
                cr.commit()
