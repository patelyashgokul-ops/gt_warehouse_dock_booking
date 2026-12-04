import logging
import uuid
from unittest.mock import patch

import psycopg2
from odoo import api, Command, fields, SUPERUSER_ID
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install')
class TestNotificationConcurrency(TransactionCase):
    def at(self, value='09:42:00'):
        return patch.object(fields.Datetime, 'now', return_value=fields.Datetime.to_datetime('2027-01-04 ' + value))

    @mute_logger('odoo.sql_db')
    def race(self, case):
        registry = self.env.registry
        ids = {}
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            suffix = uuid.uuid4().hex[:8]
            wh = env['stock.warehouse'].create(dict(name='Notification race ' + suffix, code=suffix[:5]))
            user = env['res.users'].with_context(no_reset_password=True).create(dict(name='Notification owner ' + suffix,
                login='notify_' + suffix, company_id=wh.company_id.id, company_ids=[Command.set(wh.company_id.ids)],
                group_ids=[Command.set(env.ref('gt_warehouse_dock_booking.group_dock_manager').ids)]))
            dock = env['gt.dock.door'].create(dict(name='N', code='N', company_id=wh.company_id.id, warehouse_id=wh.id))
            schedule = env['gt.dock.schedule'].create(dict(company_id=wh.company_id.id, warehouse_id=wh.id, timezone='UTC',
                notification_internal=True, notification_external=True, notification_confirmed=True, notification_owner_id=user.id))
            env['gt.dock.schedule.line'].create(dict(schedule_id=schedule.id, weekday='0', opening_time=0, closing_time=24))
            partner = env['res.partner'].create(dict(name='Race carrier', email='race@example.invalid', company_id=wh.company_id.id))
            schedule.notification_partner_ids = [Command.set(partner.ids)]
            b = env['gt.dock.booking'].create(dict(company_id=wh.company_id.id, warehouse_id=wh.id, dock_id=dock.id,
                carrier_id=partner.id, planned_start='2027-01-04 09:00:00', planned_end='2027-01-04 10:00:00', vehicle_registration='RACE'))
            if case != 'rollback':
                b.action_confirm()
                if case in ('waiting', 'start_waiting'):
                    with self.at('09:00:00'): b.action_register_arrival()
                if case == 'complete_overrun':
                    with self.at('09:00:00'): b.action_register_arrival()
                    with self.at('09:10:00'): b.action_start_operation()
            if case in ('email', 'retry', 'policy'):
                event = b.event_ids.filtered(lambda e: e.event_type == 'confirmed')
                env['gt.dock.notification']._event_intents(b, event)
                n = env['gt.dock.notification'].search([('booking_id', '=', b.id), ('notification_type', '=', 'confirmed')])
                if case == 'retry':
                    with patch.object(type(env['mail.template']), 'send_mail', side_effect=RuntimeError('controlled prepare failure')):
                        env['gt.dock.notification']._process_pending(n, fields.Datetime.to_datetime('2027-01-04 09:35:00'))
                    self.assertEqual(n.state, 'failed')
                ids['n'] = n.id
            ids.update(wh=wh.id, company=wh.company_id.id, b=b.id, schedule=schedule.id)
            cr.commit()

        def run(env, second=False):
            b = env['gt.dock.booking'].browse(ids['b'])
            service = env['gt.dock.notification']
            cutoff = fields.Datetime.to_datetime('2027-01-04 10:25:00' if case == 'complete_overrun' else '2027-01-04 09:42:00')
            with self.at('10:25:00' if case == 'complete_overrun' else '09:42:00'):
                if case == 'rollback':
                    b.action_confirm()
                elif case in ('email', 'retry'):
                    service._process_pending(service.browse(ids['n']), cutoff)
                elif case == 'policy':
                    if not second: env['gt.dock.schedule'].browse(ids['schedule']).write({'notification_external': False})
                    else: service._process_pending(service.browse(ids['n']), cutoff)
                elif not second and case == 'start_waiting':
                    b.action_start_operation()
                elif not second and case == 'complete_overrun':
                    b.action_complete_operation()
                elif not second and case == 'reschedule':
                    b._reschedule(b.dock_id, '2027-01-04 11:00:00', '2027-01-04 12:00:00', 'New appointment',
                        (b.dock_id.id, b.planned_start, b.planned_end, b.reschedule_count))
                else:
                    env['gt.dock.door']._lock_warehouses(b.warehouse_id)
                    b.invalidate_recordset()
                    service._reconcile(b, cutoff)

        with registry.cursor() as first, registry.cursor() as second:
            env_a, env_b = [api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [ids['company']]}) for cr in (first, second)]
            first.execute("SELECT pg_backend_pid(),current_setting('transaction_isolation')")
            pid_a, isolation = first.fetchone()
            second.execute('SELECT pg_backend_pid(),count(*) FROM gt_dock_notification')
            pid_b, _ = second.fetchone()
            self.assertNotEqual(pid_a, pid_b)
            self.assertEqual(isolation, 'repeatable read')
            run(env_a)
            if case == 'rollback':
                first.rollback()
                second.rollback()
            else:
                first.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure): run(env_b, True)
                second.rollback()
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [ids['company']]})
            if case != 'rollback': run(env, True)
            cr.commit()
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [ids['company']]})
            b = env['gt.dock.booking'].browse(ids['b'])
            notes = env['gt.dock.notification'].search([('booking_id', '=', b.id)])
            cr.execute('SELECT deduplication_key FROM gt_dock_notification WHERE booking_id=%s GROUP BY deduplication_key HAVING count(*)>1', [b.id])
            self.assertEqual(cr.fetchall(), [])
            if case in ('email', 'retry'):
                self.assertEqual(len(notes), 1)
                self.assertEqual(notes.state, 'queued')
                self.assertEqual(len(notes.mail_mail_id), 1)
                self.assertEqual(env['mail.mail'].search_count([('model', '=', 'gt.dock.notification'), ('res_id', '=', notes.id)]), 1)
            elif case == 'waiting':
                self.assertEqual(len(notes.filtered(lambda n:n.notification_type == 'excessive_waiting')), 1)
                env['gt.dock.notification']._process_pending(notes, fields.Datetime.to_datetime('2027-01-04 09:42:00'))
                self.assertEqual(len(notes.mail_activity_id), 1)
            elif case in ('start_waiting', 'complete_overrun', 'reschedule'):
                self.assertFalse(notes.filtered('condition_active'))
            elif case == 'policy':
                self.assertEqual(notes.state, 'skipped')
                self.assertFalse(notes.mail_mail_id)
            elif case == 'rollback':
                self.assertEqual(b.state, 'draft')
                self.assertFalse(b.event_ids.filtered(lambda e:e.event_type == 'confirmed'))
                self.assertFalse(notes)
            _logger.info('NOTIFY-RACE %s backends=%s/%s isolation=%s stale=%s whole-transaction retry PASS; committed notifications=%s states=%s',
                case, pid_a, pid_b, isolation, 'rolled back' if case == 'rollback' else '40001', notes.ids, notes.mapped('state'))

    def test_01_two_waiting_monitors(self): self.race('waiting')
    def test_02_two_email_processors(self): self.race('email')
    def test_03_two_preparation_retries(self): self.race('retry')
    def test_04_start_during_waiting_detection(self): self.race('start_waiting')
    def test_05_completion_during_overrun_detection(self): self.race('complete_overrun')
    def test_06_reschedule_during_no_show_detection(self): self.race('reschedule')
    def test_07_policy_change_during_preparation(self): self.race('policy')
    def test_08_event_transaction_rollback(self): self.race('rollback')
