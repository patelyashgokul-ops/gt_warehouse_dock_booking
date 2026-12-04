from datetime import datetime

from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger
from psycopg2 import IntegrityError

from .common import DockCase


@tagged('post_install', '-at_install')
class TestConfiguration(DockCase):
    def assert_rejected(self, callback, exceptions=(ValidationError, IntegrityError, AccessError, ValueError)):
        with self.assertRaises(exceptions), self.cr.savepoint():
            callback()

    def assert_access_denied(self, callback):
        self.assert_rejected(callback, exceptions=AccessError)

    def test_dock_modes_and_normalization(self):
        self.assertEqual(self.make_dock(' ab-01 ').code, 'AB-01')
        self.assertEqual({self.loading.operation_type, self.unloading.operation_type, self.both.operation_type}, {'loading', 'unloading', 'both'})
        self.assertEqual(self.make_dock('LOAD', warehouse=self.a2).code, 'LOAD')

    @mute_logger('odoo.sql_db')
    def test_dock_unique_including_archive(self):
        self.loading.active = False
        self.assert_rejected(lambda: self.make_dock(' load '))
        self.loading.active = True
        self.assertTrue(self.loading.active)

    def test_invalid_codes(self):
        for code in ('', '   ', '@DOCK', 'D 1', 'D' * 33):
            self.assert_rejected(lambda: self.make_dock(code))

    def test_warehouse_and_company_integrity(self):
        self.assert_rejected(lambda: self.make_dock('BAD', company_id=self.company_b.id))
        self.assert_rejected(lambda: self.loading.write({'company_id': self.company_b.id}))
        self.assert_rejected(lambda: self.loading.write({'warehouse_id': self.a2.id}))
        self.assert_rejected(lambda: self.a1.write({'company_id': self.company_b.id}))

    def test_inactive_warehouse_and_unarchive(self):
        self.a2.active = False
        self.assert_rejected(lambda: self.make_dock('INACTIVE', warehouse=self.a2))
        dock = self.make_dock('ARCHIVED', warehouse=self.a2, active=False)
        self.assert_rejected(lambda: dock.write({'active': True}))

    @mute_logger('odoo.sql_db')
    def test_location_mapping(self):
        self.loading.location_id = self.a1.lot_stock_id
        self.assert_rejected(lambda: self.unloading.write({'location_id': self.a1.lot_stock_id.id}))
        self.assert_rejected(lambda: self.unloading.write({'location_id': self.a2.lot_stock_id.id}))
        self.assert_rejected(lambda: self.unloading.write({'location_id': self.b1.lot_stock_id.id}))
        self.assert_rejected(lambda: self.a1.lot_stock_id.write({'location_id': self.a2.view_location_id.id}))
        self.loading.active = False
        self.assert_rejected(lambda: self.unloading.write({'location_id': self.a1.lot_stock_id.id}))

    def test_working_periods_and_coverage(self):
        self.period()
        self.period(14, 18)
        self.assertTrue(self.schedule.covers_interval('2027-01-04 08:00:00', '2027-01-04 13:00:00'))
        self.assertFalse(self.schedule.covers_interval('2027-01-04 12:00:00', '2027-01-04 15:00:00'))
        self.assertFalse(self.schedule.covers_interval('2027-01-03 08:00:00', '2027-01-03 09:00:00'))
        self.assertEqual(self.schedule.available_working_minutes('2027-01-04 00:00:00', '2027-01-05 00:00:00'), 540)
        self.schedule.active = False
        self.assertEqual(self.schedule.available_working_minutes('2027-01-04 00:00:00', '2027-01-05 00:00:00'), 0)

    def test_period_overlap_adjacency_and_archive(self):
        first = self.period()
        self.assert_rejected(lambda: self.period(12, 14))
        self.period(13, 18)
        self.assertTrue(self.schedule.covers_interval('2027-01-04 08:00:00', '2027-01-04 18:00:00'))
        first.active = False
        self.period(8, 12)
        self.assert_rejected(lambda: first.write({'active': True}))

    @mute_logger('odoo.sql_db')
    def test_invalid_working_periods(self):
        for start, end in ((8, 8), (13, 8), (-1, 8), (23, 25), (8.0001, 13), (float('nan'), 13)):
            self.assert_rejected(lambda: self.period(start, end))
        self.assert_rejected(lambda: self.period(8, 10, weekday='9'))

    def test_midnight_all_day_and_overnight(self):
        self.period(22, 24)
        self.period(0, 2, weekday='1')
        self.assertTrue(self.schedule.covers_interval('2027-01-04 23:00:00', '2027-01-05 01:00:00'))
        self.period(0, 24, weekday='2')
        self.assertEqual(self.schedule.available_working_minutes('2027-01-06 00:00:00', '2027-01-07 00:00:00'), 1440)

    def test_timezone_conversion(self):
        self.schedule.timezone = 'Asia/Kolkata'
        self.period()
        self.assertEqual(self.schedule.warehouse_local_datetime('2027-01-04 02:30:00').hour, 8)
        self.assertTrue(self.schedule.covers_interval('2027-01-04 02:30:00', '2027-01-04 07:30:00'))
        self.assert_rejected(lambda: self.schedule.write({'timezone': 'Invalid/Zone'}))
        self.assert_rejected(lambda: self.schedule.covers_interval('2027-01-04 08:00:00', '2027-01-04 07:00:00'))

    def test_dst_all_day_actual_elapsed_minutes(self):
        self.schedule.timezone = 'America/New_York'
        self.period(0, 24, weekday='6')
        self.assertEqual(self.schedule.available_working_minutes('2027-03-14 05:00:00', '2027-03-15 04:00:00'), 1380)
        self.assertEqual(self.schedule.available_working_minutes('2027-11-07 04:00:00', '2027-11-08 05:00:00'), 1500)

    def test_dst_unsafe_endpoints_fail_closed(self):
        self.schedule.timezone = 'America/New_York'
        line = self.period(2, 4, weekday='6')
        self.assertEqual(self.schedule.available_working_minutes('2027-03-14 05:00:00', '2027-03-15 04:00:00'), 0)
        line.write({'opening_time': 1, 'closing_time': 3})
        self.assertEqual(self.schedule.available_working_minutes('2027-11-07 04:00:00', '2027-11-08 05:00:00'), 0)

    @mute_logger('odoo.sql_db')
    def test_schedule_unique_and_thresholds(self):
        for values in ({'late_arrival_grace_minutes': -1}, {'no_show_grace_minutes': -1}, {'waiting_alert_minutes': 0}):
            self.assert_rejected(lambda: self.schedule.write(values))
        self.assert_rejected(lambda: self.schedule.copy())
        self.schedule.active = False
        self.assert_rejected(lambda: self.env['gt.dock.schedule'].create({'company_id': self.company_a.id, 'warehouse_id': self.a1.id}))

    def test_block_overlap_adjacency_and_other_dock(self):
        block = self.env['gt.dock.block'].create(self.block_values())
        self.assert_rejected(lambda: self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 11:00:00')))
        self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 12:00:00', end='2027-01-04 13:00:00'))
        self.env['gt.dock.block'].create(self.block_values(dock=self.loading))
        self.assertTrue(self.both.is_blocked('2027-01-04 11:00:00', '2027-01-04 12:00:00'))
        self.assertFalse(self.both.is_blocked('2027-01-04 09:00:00', '2027-01-04 10:00:00'))
        block.active = False
        self.env['gt.dock.block'].create(self.block_values())
        self.assert_rejected(lambda: block.write({'active': True}))

    @mute_logger('odoo.sql_db')
    def test_block_invalid_values(self):
        for values in ({'end_datetime': '2027-01-04 09:00:00'}, {'end_datetime': '2027-01-04 10:00:00'},
                       {'reason': '   '}, {'warehouse_id': self.a2.id}, {'dock_id': self.other.id}, {'company_id': self.company_b.id}):
            vals = self.block_values()
            vals.update(values)
            self.assert_rejected(lambda: self.env['gt.dock.block'].create(vals))

    def test_manager_access_without_inventory_roles(self):
        dock = self.as_user(self.env['gt.dock.door']).create({'name': 'Manager dock', 'code': 'MANAGER', 'company_id': self.company_a.id, 'warehouse_id': self.a1.id})
        dock.write({'notes': 'Manager updated'})
        dock.action_archive()
        dock.action_unarchive()
        self.assertTrue(dock.active)
        self.assertFalse(self.users['manager'].has_group('stock.group_stock_user'))
        self.assertEqual(self.as_user(self.a1).name, 'Warehouse A1')
        self.assertEqual(self.as_user(self.a1.lot_stock_id).usage, 'internal')
        self.assert_rejected(lambda: self.as_user(self.a1).write({'name': 'Unauthorized warehouse edit'}))

    def test_operational_roles_read_only_all_models(self):
        line = self.period()
        block = self.env['gt.dock.block'].create(self.block_values())
        for role in ('scheduler', 'gate_operator', 'operator'):
            for record in (self.loading, self.schedule, line, block):
                user_record = self.as_user(record, role)
                self.assertTrue(user_record.read())
                self.assert_access_denied(lambda: user_record.write({'active': False}))
                self.assert_access_denied(lambda: user_record.action_archive())
                self.assert_access_denied(lambda: user_record.unlink())
            self.assert_access_denied(lambda: self.as_user(self.env['gt.dock.block'], role).create(self.block_values()))
            self.assert_access_denied(lambda: self.as_user(self.env['gt.dock.schedule.line'], role).create({'schedule_id': self.schedule.id, 'weekday': '1', 'opening_time': 8, 'closing_time': 9}))

    def test_no_group_no_access(self):
        for model in ('gt.dock.door', 'gt.dock.schedule', 'gt.dock.schedule.line', 'gt.dock.block'):
            records = self.as_user(self.env[model], 'unauthorized')
            self.assert_access_denied(lambda: records.search([]))
        self.assert_access_denied(lambda: self.as_user(self.loading, 'unauthorized').is_blocked('2027-01-04 10:00:00', '2027-01-04 11:00:00'))

    def test_global_company_rules_and_switching(self):
        manager_doors = self.as_user(self.env['gt.dock.door'])
        self.assertNotIn(self.other, manager_doors.search([]))
        self.assert_access_denied(lambda: self.as_user(self.other).read(['name']))
        self.assert_access_denied(lambda: self.as_user(self.other).write({'notes': 'Cross-company'}))
        self.assert_access_denied(lambda: manager_doors.create({'name': 'Hidden', 'code': 'HIDDEN', 'company_id': self.company_b.id, 'warehouse_id': self.b1.id}))
        self.assertIn(self.other, self.as_user(self.env['gt.dock.door'], companies=[self.company_b.id]).search([]))
        self.assertIn(self.other, self.as_user(self.env['gt.dock.door'], companies=[self.company_a.id, self.company_b.id]).search([]))
        self.assert_access_denied(lambda: self.as_user(self.env['gt.dock.door']).create({'name': 'Bad', 'code': 'BAD', 'company_id': self.company_a.id, 'warehouse_id': self.b1.id}))

    def test_delete_denied_even_manager_and_revision_protected(self):
        line = self.period()
        block = self.env['gt.dock.block'].create(self.block_values())
        for record in (self.loading, self.schedule, line, block):
            self.assert_access_denied(lambda: self.as_user(record).unlink())
        self.assert_access_denied(lambda: self.a1.write({'gt_dock_revision': 0}))
        self.assert_access_denied(lambda: self.env['stock.warehouse'].with_context(default_gt_dock_revision=99).create({'name': 'Internal bypass', 'code': 'BYPAS'}))
        self.assert_access_denied(lambda: self.as_user(self.a1).write({'gt_dock_revision': 0}))
        self.assert_access_denied(lambda: self.as_user(self.env['stock.warehouse']).create({'name': 'Bad', 'code': 'BAD', 'gt_dock_revision': 1}))

    def test_multi_record_write_and_rollback(self):
        doors = self.as_user(self.loading | self.unloading)
        doors.write({'notes': 'Batch import-equivalent'})
        self.assertEqual(doors.mapped('notes'), ['Batch import-equivalent', 'Batch import-equivalent'])
        self.assert_rejected(lambda: doors.write({'company_id': self.company_b.id}))
        self.assertEqual(doors.company_id, self.company_a)
        before = self.env['gt.dock.block'].search_count([])
        self.assert_rejected(lambda: self.env['gt.dock.block'].create([self.block_values(), self.block_values()]))
        self.assertEqual(self.env['gt.dock.block'].search_count([]), before)

    def test_chatter_and_attachment_boundaries(self):
        self.as_user(self.loading).write({'name': 'Tracked name'})
        self.env.flush_all()
        self.assertTrue(self.loading.message_ids)
        attachment = self.env['ir.attachment'].create({'name': 'private.txt', 'raw': b'private', 'res_model': self.other._name, 'res_id': self.other.id})
        self.assertEqual(bytes(self.as_user(attachment, companies=[self.company_b.id]).raw), b'private')
        self.assert_access_denied(lambda: self.as_user(attachment).read(['raw']))
        self.assert_access_denied(lambda: self.as_user(self.other).message_post(body='Cross-company'))
        self.assert_access_denied(lambda: self.as_user(self.loading, 'scheduler').message_post(body='Unauthorized configuration chatter'))
        message = self.other.message_post(body='Company B internal configuration')
        self.assert_access_denied(lambda: self.as_user(message).read(['body']))

    def test_defaults_and_nested_working_periods(self):
        dock = self.as_user(self.env['gt.dock.door']).with_context(default_warehouse_id=self.a1.id).create({
            'name': 'Default warehouse', 'code': 'DEFAULT', 'company_id': self.company_a.id})
        self.assertEqual(dock.warehouse_id, self.a1)
        line = self.as_user(self.env['gt.dock.schedule.line']).with_context(default_schedule_id=self.schedule.id).create({
            'weekday': '1', 'opening_time': 8, 'closing_time': 9})
        self.assertEqual(line.warehouse_id, self.a1)
        self.assert_rejected(lambda: self.as_user(self.schedule).write({'line_ids': [
            Command.create({'weekday': '2', 'opening_time': 8, 'closing_time': 10}),
            Command.create({'weekday': '2', 'opening_time': 9, 'closing_time': 11})]}))
        self.assertFalse(self.schedule.line_ids.filtered(lambda r: r.weekday == '2'))

    def test_chatter_author_and_recipient_cannot_bypass_parent(self):
        message = self.as_user(self.other, companies=[self.company_b.id]).message_post(
            body='Company B', partner_ids=self.users['unauthorized'].partner_id.ids)
        self.assert_access_denied(lambda: self.as_user(message).read(['body']))
        self.assert_access_denied(lambda: self.as_user(message, 'unauthorized', companies=[self.company_b.id]).read(['body']))
        self.assertTrue(self.as_user(message, companies=[self.company_b.id]).read(['body']))
        self.assertNotIn(message, self.as_user(self.env['mail.message']).search([('model', '=', 'gt.dock.door')]))

    def test_configuration_attachments_cannot_be_published(self):
        Attachment = self.as_user(self.env['ir.attachment'])
        values = {'name': 'Internal.txt', 'raw': b'internal', 'res_model': self.loading._name, 'res_id': self.loading.id}
        self.assert_access_denied(lambda: Attachment.create(dict(values, public=True)))
        self.assert_access_denied(lambda: Attachment.with_context(default_public=True).create(values))
        attachment = Attachment.create(values)
        self.assert_access_denied(lambda: attachment.write({'public': True}))
        self.assert_access_denied(lambda: attachment.write({'access_token': 'bypass'}))
        self.assert_access_denied(lambda: attachment.write({'res_id': 0}))
        self.assert_access_denied(lambda: self.as_user(attachment, 'unauthorized').read(['raw']))

    def test_stock_unchanged(self):
        before = {model: self.env[model].search_count([]) for model in ('stock.move', 'stock.quant', 'stock.picking')}
        dock = self.make_dock('NOSTOCK')
        self.env['gt.dock.block'].create(self.block_values(dock=dock))
        self.period()
        dock.active = False
        self.assertEqual(before, {model: self.env[model].search_count([]) for model in before})

    def test_actions_and_views_exist(self):
        for key in ('door', 'schedule', 'block'):
            action = self.env.ref('gt_warehouse_dock_booking.action_dock_' + key)
            self.assertEqual(action.res_model, 'gt.dock.' + key)
            result = self.as_user(self.env[action.res_model]).get_views([(False, 'list'), (False, 'form')])
            self.assertIn('views', result)
