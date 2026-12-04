from datetime import datetime
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import Form, tagged
from odoo.tools import mute_logger
from psycopg2 import IntegrityError

from .common import DockCase


@tagged('post_install', '-at_install')
class TestBooking(DockCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['gt.dock.schedule.line'].create([
            dict(schedule_id=cls.schedule.id, weekday='0', opening_time=8, closing_time=13),
            dict(schedule_id=cls.schedule.id, weekday='0', opening_time=14, closing_time=18)])

    def booking(self, dock=None, start='2027-01-04 09:00:00', end='2027-01-04 10:00:00', **extra):
        dock = dock or self.both
        values = dict(company_id=dock.company_id.id, warehouse_id=dock.warehouse_id.id,
            dock_id=dock.id, planned_start=start, planned_end=end, vehicle_registration=' gj-02-4582 ')
        values.update(extra)
        return self.env['gt.dock.booking'].create(values)

    def rejected(self, call, error=(ValidationError, AccessError, IntegrityError, ValueError)):
        with self.assertRaises(error), self.cr.savepoint():
            call()

    def wizard(self, b, dock=None, start='2027-01-04 10:00:00', end='2027-01-04 11:00:00', reason='Carrier requested change'):
        return self.env['gt.dock.reschedule.wizard'].create(dict(booking_id=b.id, new_dock_id=(dock or b.dock_id).id,
            new_planned_start=start, new_planned_end=end, reason=reason))

    def picking(self, operation='incoming', warehouse=None):
        wh = warehouse or self.a1
        t = wh.in_type_id if operation == 'incoming' else wh.out_type_id if operation == 'outgoing' else wh.int_type_id
        return self.env['stock.picking'].create(dict(picking_type_id=t.id, location_id=t.default_location_src_id.id,
            location_dest_id=t.default_location_dest_id.id))

    def link(self, b, p):
        return self.env['gt.dock.booking.picking'].create(dict(booking_id=b.id, picking_id=p.id))

    def test_customer_form_creates_server_generated_reference(self):
        with Form(self.as_user(self.env['gt.dock.booking'], 'scheduler'),
                  view='gt_warehouse_dock_booking.view_booking_form') as form:
            form.warehouse_id = self.a1
            form.dock_id = self.both
            form.planned_start = datetime(2027, 1, 4, 9)
            form.planned_end = datetime(2027, 1, 4, 10)
            form.vehicle_registration = 'FORM CUSTOMER 01'
        booking = form.record
        self.assertTrue(booking.name)
        self.assertEqual(booking.state, 'draft')
        self.assertEqual(booking.event_ids.mapped('event_type'), ['created'])
        self.as_user(booking, 'scheduler').action_confirm()
        self.assertEqual(booking.state, 'confirmed')

    def test_draft_reference_vehicle_and_fields(self):
        a = self.booking(driver_name='Driver', driver_phone='+91 123', vehicle_type='Truck', trailer_registration='Trailer', transport_reference='Waybill')
        b = self.booking()
        self.assertEqual(a.state, 'draft')
        self.assertNotEqual(a.name, b.name)
        self.assertTrue(a.name.startswith('DOCK/'))
        self.assertEqual(a.vehicle_registration, 'GJ-02-4582')
        self.assertEqual(a.planned_duration_minutes, 60)
        self.assertEqual(a.warehouse_timezone, 'UTC')
        self.assertEqual(a.event_ids.event_type, 'created')
        self.assertEqual(a.driver_name, 'Driver')

    @mute_logger('odoo.sql_db')
    def test_reference_database_unique_and_protected(self):
        a, b = self.booking(), self.booking()
        self.rejected(lambda: b.write({'name': a.name}), AccessError)
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            self.cr.execute('UPDATE gt_dock_booking SET name=%s WHERE id=%s', [a.name, b.id])
        self.rejected(lambda: self.booking(name='CUSTOM'), AccessError)

    def test_missing_sequence(self):
        with patch.object(type(self.env['ir.sequence']), 'next_by_code', return_value=False):
            self.rejected(lambda: self.booking(), ValidationError)

    def test_company_sequence_selection(self):
        self.env['ir.sequence'].create(dict(name='Company sequence', code='gt.dock.booking', prefix='COMPANY/', padding=4, company_id=self.company_a.id))
        self.assertTrue(self.booking().name.startswith('COMPANY/'))

    def test_confirm_repeated_cancel_repeated(self):
        b = self.booking()
        b.action_confirm()
        b.action_confirm()
        self.assertEqual(b.state, 'confirmed')
        self.assertEqual(len(b.event_ids), 2)
        self.assertEqual(b.confirmed_by_id, self.env.user)
        b.action_cancel('Carrier cancelled')
        b.action_cancel('Repeated request')
        self.assertEqual(len(b.event_ids), 3)
        self.assertEqual(b.cancellation_reason, 'Carrier cancelled')
        self.rejected(b.action_confirm)

    def test_draft_cancel_requires_reason(self):
        b = self.booking()
        self.rejected(lambda: b.action_cancel('  '))
        b.action_cancel('No longer required')
        self.assertEqual(b.state, 'cancelled')

    @mute_logger('odoo.sql_db')
    def test_invalid_intervals(self):
        for start, end in [('2027-01-04 10:00:00','2027-01-04 09:00:00'),
                           ('2027-01-04 09:00:00','2027-01-04 09:00:00'),
                           ('2027-01-04 09:00:01','2027-01-04 10:00:00'), ('invalid', '2027-01-04 10:00:00')]:
            with self.subTest(start=start, end=end):
                self.rejected(lambda: self.booking(start=start, end=end))

    def test_missing_confirmation_fields(self):
        for vals in [dict(vehicle_registration=False), dict(dock_id=False), dict(planned_start=False), dict(planned_end=False)]:
            b = self.booking()
            b.write(vals)
            self.rejected(b.action_confirm)
            self.assertEqual(b.state, 'draft')
        b = self.env['gt.dock.booking'].with_context(default_vehicle_registration='   ').create(dict(
            company_id=self.company_a.id,warehouse_id=self.a1.id,dock_id=self.both.id,
            planned_start='2027-01-04 09:00:00',planned_end='2027-01-04 10:00:00'))
        self.assertFalse(b.vehicle_registration)
        self.rejected(b.action_confirm)

    def test_capacity_overlap_shapes(self):
        self.booking().action_confirm()
        for start, end in [('09:00','10:00'),('09:30','10:30'),('09:15','09:45'),('08:00','11:00')]:
            with self.subTest(start=start, end=end):
                b = self.booking(start='2027-01-04 '+start+':00', end='2027-01-04 '+end+':00')
                self.rejected(b.action_confirm)

    def test_adjacent_different_docks_and_provisional_drafts(self):
        self.booking()
        self.booking().action_confirm()
        self.booking(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00').action_confirm()
        self.booking(dock=self.unloading).action_confirm()

    def test_dual_purpose_shared_physical_capacity(self):
        self.booking(operation_type='loading').action_confirm()
        self.rejected(self.booking(operation_type='unloading').action_confirm)

    def test_cancel_releases_capacity(self):
        b = self.booking()
        b.action_confirm()
        b.action_cancel('Free slot')
        self.booking().action_confirm()

    def test_incompatible_inactive_dock(self):
        self.rejected(lambda: self.booking(dock=self.loading))
        self.loading.active = False
        self.rejected(lambda: self.booking(dock=self.loading, operation_type='loading'))
        self.rejected(lambda: self.booking(warehouse_id=self.a2.id))

    def test_working_hours_complete_coverage(self):
        for start, end in [('07:30', '08:30'),('12:30','14:30'),('17:30','18:30')]:
            with self.subTest(start=start):
                b = self.booking(start='2027-01-04 '+start+':00', end='2027-01-04 '+end+':00')
                self.rejected(b.action_confirm)
        self.rejected(self.booking(start='2027-01-05 09:00:00', end='2027-01-05 10:00:00').action_confirm)
        self.booking(start='2027-01-04 14:30:00', end='2027-01-04 16:00:00').action_confirm()

    def test_missing_disabled_schedule(self):
        self.rejected(self.booking(dock=self.make_dock('NOSCHEDULE', warehouse=self.a2)).action_confirm)
        self.schedule.active = False
        self.rejected(self.booking().action_confirm)

    def test_timezone_conversion(self):
        self.schedule.timezone = 'Asia/Kolkata'
        self.booking(start='2027-01-04 03:30:00', end='2027-01-04 04:30:00').action_confirm()
        self.rejected(self.booking(start='2027-01-04 11:30:00', end='2027-01-04 13:00:00').action_confirm)

    def test_overnight_adjacent_periods(self):
        self.period(22, 24)
        self.period(0, 2, weekday='1')
        self.booking(start='2027-01-04 23:00:00', end='2027-01-05 01:00:00').action_confirm()
        self.period(13, 14)
        self.booking(start='2027-01-04 12:30:00', end='2027-01-04 14:30:00').action_confirm()

    def test_booking_dst_fail_closed(self):
        self.schedule.timezone = 'America/New_York'
        self.period(1, 2, weekday='6')
        self.rejected(self.booking(start='2027-11-07 05:00:00', end='2027-11-07 06:00:00').action_confirm)
        self.period(3, 4, weekday='6')
        self.booking(start='2027-03-14 07:00:00', end='2027-03-14 08:00:00').action_confirm()

    def test_maintenance_boundaries_archive_other_dock(self):
        block = self.env['gt.dock.block'].create(self.block_values())
        self.booking().action_confirm()
        for start, end in [('10:00', '11:00'), ('11:30', '12:30')]:
            b = self.booking(start='2027-01-04 '+start+':00', end='2027-01-04 '+end+':00')
            self.rejected(b.action_confirm)
        self.booking(start='2027-01-04 12:00:00', end='2027-01-04 13:00:00').action_confirm()
        self.booking(dock=self.unloading, start='2027-01-04 10:00:00', end='2027-01-04 11:00:00').action_confirm()
        block.active = False
        self.booking(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00').action_confirm()
        self.rejected(lambda: block.write({'active': True}))

    def test_configuration_guards_and_rollback(self):
        self.booking().action_confirm()
        for call in [lambda: self.both.write({'active':False}), lambda: self.both.write({'operation_type':'loading'}),
                     lambda: self.schedule.write({'active':False}), lambda: self.schedule.write({'timezone':'America/New_York'}),
                     lambda: self.schedule.line_ids[0].write({'opening_time':10}),
                     lambda: self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 09:30:00'))]:
            self.rejected(call)
        self.assertTrue(self.both.active)
        self.assertEqual(self.schedule.timezone, 'UTC')
        self.env['gt.dock.block'].create(self.block_values())  # adjacent is allowed
        self.schedule.line_ids[1].write({'closing_time':19})

    def test_reschedule_snapshots_counts_and_pickings(self):
        b = self.booking()
        p = self.picking()
        self.link(b, p)
        b.action_confirm()
        name = b.name
        self.wizard(b).action_apply()
        self.wizard(b, dock=self.unloading, start='2027-01-04 11:00:00', end='2027-01-04 12:00:00').action_apply()
        self.assertEqual(b.reschedule_count, 2)
        self.assertEqual(b.name, name)
        self.assertEqual(b.picking_link_ids.picking_id, p)
        events = b.event_ids.filtered(lambda e: e.event_type == 'rescheduled').sorted('id')
        self.assertEqual(events[0].previous_planned_start, datetime(2027, 1, 4, 9))
        self.assertEqual(events[-1].new_dock_id, self.unloading)
        self.booking().action_confirm()  # old slot released

    def test_reschedule_same_time_dock_only(self):
        b = self.booking()
        b.action_confirm()
        self.wizard(b, dock=self.unloading, start='2027-01-04 09:00:00', end='2027-01-04 10:00:00').action_apply()
        self.assertEqual(b.dock_id, self.unloading)

    def test_reschedule_rejections_preserve_original(self):
        b = self.booking()
        b.action_confirm()
        self.booking(start='2027-01-04 10:00:00', end='2027-01-04 11:00:00').action_confirm()
        for kwargs in [dict(reason=' '), dict(dock=self.loading), {}, dict(start='2027-01-04 12:00:00', end='2027-01-04 15:00:00'), dict(start='2027-01-04 09:00:00', end='2027-01-04 10:00:00')]:
            w = self.wizard(b, **kwargs)
            self.rejected(w.action_apply)
            self.assertEqual(b.planned_start, datetime(2027, 1, 4, 9))
            self.assertEqual(b.reschedule_count, 0)
        self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 11:00:00'))
        self.rejected(self.wizard(b, start='2027-01-04 11:00:00', end='2027-01-04 12:00:00').action_apply)

    def test_stale_wizard_and_snapshot_tampering(self):
        b = self.booking()
        b.action_confirm()
        w = self.wizard(b)
        self.rejected(lambda: w.write({'current_revision':10}), AccessError)
        self.wizard(b, start='2027-01-04 11:00:00', end='2027-01-04 12:00:00').action_apply()
        self.rejected(w.action_apply)

    def test_walk_in_normal_validation(self):
        b = self.booking(booking_type='walk_in')
        b.action_confirm()
        self.assertEqual(b.booking_type, 'walk_in')
        self.assertFalse(any('arriv' in e.event_type for e in b.event_ids))
        self.rejected(self.booking(booking_type='walk_in').action_confirm)
        self.rejected(self.booking(booking_type='walk_in', start='2027-01-04 07:00:00', end='2027-01-04 08:00:00').action_confirm)

    def test_availability_and_current_exclusion(self):
        b = self.booking()
        args = (self.a1.id, 'unloading', b.planned_start, b.planned_end)
        self.assertIn(self.both.id, self.env['gt.dock.booking'].find_available_docks(*args))
        b.action_confirm()
        self.assertNotIn(self.both.id, self.env['gt.dock.booking'].find_available_docks(*args))
        self.assertIn(self.both.id, self.env['gt.dock.booking'].find_available_docks(*args, booking_id=b.id))
        self.assertNotIn(self.loading.id, self.env['gt.dock.booking'].find_available_docks(*args))

    def test_copy_new_draft_without_history_or_links(self):
        b = self.booking()
        self.link(b, self.picking())
        b.action_confirm()
        b.action_cancel('Rebook')
        c = b.copy()
        self.assertNotEqual(c.name, b.name)
        self.assertEqual(c.state, 'draft')
        self.assertFalse(c.picking_link_ids)
        self.assertFalse(c.confirmation_datetime)
        self.assertFalse(c.cancellation_reason)
        self.assertEqual(c.event_ids.event_type, 'created')

    def test_link_multiple_receipts_and_deliveries(self):
        for operation, dock, booking_operation in [('incoming', self.unloading, 'unloading'), ('outgoing', self.loading, 'loading')]:
            b = self.booking(dock=dock, operation_type=booking_operation)
            for i in range(3):
                self.link(b, self.picking(operation))
            b.action_confirm()
            self.assertEqual(b.picking_count, 3)

    @mute_logger('odoo.sql_db')
    def test_invalid_stock_links_and_pair_uniqueness(self):
        b = self.booking()
        for p in [self.picking('outgoing'), self.picking('internal'), self.picking(warehouse=self.a2), self.picking(warehouse=self.b1)]:
            self.rejected(lambda: self.link(b, p))
        p = self.picking()
        self.link(b, p)
        self.rejected(lambda: self.link(b, p))
        self.rejected(lambda: b.write({'operation_type':'loading'}))

    def test_picking_provisional_exclusivity_and_history(self):
        p = self.picking()
        a, b = self.booking(), self.booking(dock=self.unloading)
        self.link(a, p)
        self.link(b, p)
        a.action_confirm()
        self.rejected(b.action_confirm)
        a.action_cancel('Carrier changed')
        b.action_confirm()
        self.assertEqual(a.picking_link_ids.picking_id, p)
        self.rejected(a.picking_link_ids.unlink)
        self.rejected(lambda: self.link(b, self.picking()))

    def test_cancelled_or_completed_transfer_before_confirm(self):
        for terminal in ['done','cancel']:
            p, b = self.picking(), self.booking()
            self.link(b, p)
            # Test fixture state, independent of inventory quantities.
            p.write({'state': terminal})
            self.rejected(b.action_confirm)
            self.rejected(lambda: self.link(self.booking(), p))

    def test_normal_stock_cancel_completion_and_integrity(self):
        p, b = self.picking(), self.booking()
        self.link(b, p)
        before = p.read(['scheduled_date','state','move_ids','move_line_ids','location_id','location_dest_id'])[0]
        b.action_confirm()
        self.wizard(b).action_apply()
        b.action_cancel('Carrier cancelled')
        self.assertEqual(before, p.read(list(k for k in before if k != 'id'))[0])
        p.action_cancel()
        self.assertEqual(p.state, 'cancel')
        self.assertTrue(b.picking_link_ids)
        self.assertTrue(b.picking_issue)
        self.rejected(lambda: p.write({'picking_type_id':self.a2.in_type_id.id}))
        self.rejected(lambda: p.picking_type_id.write({'code':'outgoing'}))

    def test_completed_link_history_survives(self):
        p, b = self.picking(), self.booking()
        self.link(b, p)
        b.action_confirm()
        p.write({'state':'done'})
        self.assertFalse(b.picking_issue)  # Phase 3: normal Inventory completion is not an exception.
        self.wizard(b).action_apply()
        self.assertTrue(b.picking_link_ids)

    def test_role_permissions_actual_users(self):
        for role in ['scheduler', 'manager']:
            b = self.as_user(self.env['gt.dock.booking'], role).create(dict(company_id=self.company_a.id, warehouse_id=self.a1.id, dock_id=self.both.id,
                planned_start='2027-01-04 09:00:00', planned_end='2027-01-04 10:00:00', vehicle_registration='TRUCK'))
            b.action_confirm()
            w = b.action_reschedule_wizard()
            wizard = b.env['gt.dock.reschedule.wizard'].browse(w['res_id'])
            wizard.write(dict(new_planned_start='2027-01-04 10:00:00',new_planned_end='2027-01-04 11:00:00',reason='Approved'))
            wizard.action_apply()
            b.action_cancel('Finished scenario')
        b = self.booking()
        for role in ['gate_operator','operator','unauthorized']:
            user_b = self.as_user(b, role)
            self.rejected(user_b.action_confirm, AccessError)
            self.rejected(lambda: user_b.action_cancel('Denied'), AccessError)
            self.rejected(user_b.action_reschedule_wizard, AccessError)
            self.rejected(lambda: self.as_user(self.env['gt.dock.booking'], role).create({'warehouse_id':self.a1.id}), AccessError)
        self.rejected(lambda: self.as_user(b, 'unauthorized').read(['name']), AccessError)
        self.rejected(lambda: self.as_user(b.event_ids, 'unauthorized').read(['reason']), AccessError)

    def test_direct_bypasses_and_immutable_history(self):
        b = self.booking()
        for vals in [dict(state='confirmed'),dict(confirmed_by_id=self.env.uid),dict(reschedule_count=99),dict(cancellation_reason='Forged')]:
            self.rejected(lambda: b.with_context(skip_security=True).write(vals), AccessError)
            self.rejected(lambda: self.booking(**vals), AccessError)
        self.rejected(lambda: self.env['gt.dock.booking'].with_context(default_state='confirmed').create({'warehouse_id':self.a1.id}), AccessError)
        self.rejected(lambda: self.env['gt.dock.event'].create({'booking_id':b.id}), AccessError)
        self.rejected(lambda: b.event_ids.write({'reason':'Forged'}), AccessError)
        self.rejected(b.event_ids.unlink, AccessError)
        b.action_confirm()
        for vals in [dict(dock_id=self.unloading.id),dict(planned_start='2027-01-04 10:00:00'),dict(vehicle_registration='OTHER'),dict(operation_type='loading')]:
            self.rejected(lambda: b.write(vals))
        self.rejected(b.unlink, AccessError)
        b.write({'notes':'Safe note'})
        b.action_cancel('End')
        self.rejected(lambda: b.write({'notes':'Rewrite'}))
        self.rejected(b.unlink, AccessError)

    def test_company_isolation_relations_events_wizards(self):
        b = self.booking(dock=self.other)
        self.rejected(lambda: self.as_user(b,'scheduler').read(['name']), AccessError)
        self.rejected(lambda: self.as_user(b.event_ids,'scheduler').read(['reason']), AccessError)
        self.rejected(lambda: self.as_user(self.env['gt.dock.booking'],'scheduler').find_available_docks(self.b1.id,'unloading','2027-01-04 09:00:00','2027-01-04 10:00:00'))
        a = self.booking()
        self.rejected(lambda: a.write({'dock_id':self.other.id}))
        self.rejected(lambda: self.as_user(self.env['gt.dock.reschedule.wizard'],'scheduler').create({'booking_id':b.id}))
        self.assertFalse(self.as_user(self.env['gt.dock.booking'],'scheduler').search([('id','=',b.id)]))

    def test_smart_buttons_permission_and_counts(self):
        p, b = self.picking(), self.booking()
        self.link(b,p)
        self.assertEqual(p.gt_dock_booking_count,1)
        self.rejected(lambda: self.as_user(p,'unauthorized').action_view_dock_bookings(), AccessError)
        self.rejected(lambda: self.as_user(b,'scheduler').action_view_pickings(), AccessError)
        self.users['scheduler'].write({'group_ids':[Command.link(self.env.ref('stock.group_stock_user').id)]})
        self.assertEqual(self.as_user(p,'scheduler').gt_dock_booking_count,1)
        self.assertEqual(self.as_user(b,'scheduler').picking_count,1)

    def test_booking_chatter_attachment_isolation(self):
        b = self.booking()
        m = b.message_post(body='Appointment detail')
        attachment = self.env['ir.attachment'].create(dict(name='dock.txt',type='binary',raw=b'abc',res_model=b._name,res_id=b.id))
        self.rejected(lambda: self.as_user(m,'unauthorized').read(['body']), AccessError)
        self.rejected(lambda: self.as_user(attachment,'unauthorized').read(['raw']), AccessError)
        self.rejected(lambda: attachment.write({'public':True}), AccessError)
        self.rejected(lambda: attachment.write({'res_id':0}), AccessError)
        self.rejected(lambda: self.env['ir.attachment'].create(dict(name='event.txt',res_model='gt.dock.event',res_id=b.event_ids.id,public=True)), AccessError)

    def test_multi_record_atomicity(self):
        a, b = self.booking(), self.booking()
        self.rejected((a|b).action_confirm)
        self.assertEqual(a.state,'draft')
        self.assertEqual(b.state,'draft')
        self.assertEqual(len(a.event_ids),1)
        other = self.booking(dock=self.other)
        self.rejected(lambda: self.as_user(a|other,'scheduler').action_confirm())
        self.assertEqual(a.state,'draft')

    def test_failure_confirmation_reservation_and_event_rollback(self):
        b = self.booking()
        with patch.object(type(self.env['gt.dock.event']), '_record_event', side_effect=RuntimeError('Injected audit failure')):
            with self.assertRaises(RuntimeError):
                b.action_confirm()
        self.assertEqual(b.state,'draft')
        self.assertFalse(b.confirmation_datetime)
        self.assertEqual(len(b.event_ids),1)
        self.booking().action_confirm()

    def test_failure_reschedule_and_cancellation_rollback(self):
        b = self.booking()
        p = self.picking()
        self.link(b,p)
        b.action_confirm()
        w = self.wizard(b)
        with patch.object(type(self.env['gt.dock.event']), '_record_event', side_effect=RuntimeError('Injected audit failure')):
            for call in [w.action_apply, lambda: b.action_cancel('Rollback')]:
                with self.assertRaises(RuntimeError):
                    call()
                self.assertEqual(b.state,'confirmed')
                self.assertEqual(b.planned_start,datetime(2027,1,4,9))
                self.assertEqual(b.reschedule_count,0)
                self.assertFalse(b.cancellation_datetime)
                self.assertEqual(len(b.event_ids),2)
        other = self.booking(dock=self.unloading)
        self.link(other,p)
        self.rejected(other.action_confirm)

    def test_failure_picking_exclusivity_validation(self):
        b = self.booking()
        self.link(b,self.picking())
        with patch.object(type(self.env['gt.dock.booking.picking']), '_validate_links', side_effect=RuntimeError('Injected exclusivity failure')):
            with self.assertRaises(RuntimeError):
                b.action_confirm()
        self.assertEqual(b.state,'draft')
        self.assertEqual(len(b.event_ids),1)

    def test_real_inventory_quantities_unchanged_and_standard_completion(self):
        product = self.env['product.product'].create({'name':'Dock stock integrity product','is_storable':True})
        p, b = self.picking(), self.booking()
        move = self.env['stock.move'].create(dict(product_id=product.id,product_uom_qty=5,
            uom_id=product.uom_id.id,picking_id=p.id,location_id=p.location_id.id,location_dest_id=p.location_dest_id.id))
        p.action_confirm()
        self.link(b,p)
        def snapshot():
            return (p.state,p.scheduled_date,move.product_uom_qty,move.quantity,
                self.env['stock.quant'].search([('product_id','=',product.id)]).read(['location_id','quantity','reserved_quantity']))
        before = snapshot()
        b.action_confirm()
        self.wizard(b).action_apply()
        self.assertEqual(snapshot(),before)
        move.quantity = 5
        p.button_validate()
        self.assertEqual(p.state,'done')
        self.assertEqual(self.env['stock.quant']._get_available_quantity(product,p.location_dest_id),5)
        self.assertTrue(b.picking_link_ids)
        b.action_cancel('Appointment history closed')
        self.assertEqual(p.state,'done')
        self.assertEqual(self.env['stock.quant']._get_available_quantity(product,p.location_dest_id),5)

    def test_hidden_booking_conflict_and_counts_use_record_rules(self):
        a, b = self.booking(), self.booking()
        p = self.picking()
        self.link(a,p)
        a.action_confirm()
        self.env['ir.access'].create(dict(name='Test booking restriction',model_id=self.env['ir.model']._get_id('gt.dock.booking'),operation='crud',domain="[('id', '!=', %s)]" % a.id))
        user_b = self.as_user(b,'scheduler')
        self.assertFalse(user_b.search([('id','=',a.id)]))
        self.rejected(lambda: self.as_user(a.event_ids,'scheduler').read(['reason']),AccessError)
        self.assertFalse(self.as_user(a.event_ids,'scheduler').search([('booking_id','=',a.id)]))
        self.users['scheduler'].write({'group_ids':[Command.link(self.env.ref('stock.group_stock_user').id)]})
        self.assertEqual(self.as_user(p,'scheduler').gt_dock_booking_count,0)
        self.rejected(user_b.action_confirm,ValidationError)
        self.assertNotIn(a.dock_id.id, user_b.find_available_docks(self.a1.id,'unloading',a.planned_start,a.planned_end))

    def test_manager_cannot_override_capacity_or_schedule(self):
        self.booking().action_confirm()
        self.rejected(self.as_user(self.booking(),'manager').action_confirm,ValidationError)
        self.rejected(self.as_user(self.booking(start='2027-01-04 07:00:00',end='2027-01-04 08:00:00'),'manager').action_confirm,ValidationError)

    def test_walk_in_maintenance_incompatible_and_unauthorized(self):
        self.env['gt.dock.block'].create(self.block_values())
        self.rejected(self.booking(booking_type='walk_in',start='2027-01-04 10:00:00',end='2027-01-04 11:00:00').action_confirm)
        self.rejected(lambda: self.booking(booking_type='walk_in',dock=self.loading))
        self.rejected(self.as_user(self.booking(booking_type='walk_in'),'gate_operator').action_confirm,AccessError)

    def test_security_defaults_and_relational_commands(self):
        b = self.booking()
        p = self.picking()
        link = self.link(b,p)
        other = self.booking()
        self.rejected(lambda: other.write({'picking_link_ids':[Command.link(link.id)]}))
        self.rejected(lambda: self.env['gt.dock.booking'].with_context(default_confirmed_by_id=self.env.uid).create({'warehouse_id':self.a1.id}),AccessError)
        b.action_confirm()
        self.rejected(lambda: b.write({'picking_link_ids':[Command.clear()]}))
        self.rejected(lambda: self.env['gt.dock.reschedule.wizard'].create({'booking_id':b.id,'current_dock_id':self.loading.id}),AccessError)

    def test_views_and_wizard_acl(self):
        for name in ('view_booking_list','view_booking_form','view_booking_search','view_reschedule_form','view_cancel_form','view_picking_dock_booking'):
            self.assertTrue(self.env.ref('gt_warehouse_dock_booking.'+name))
        b = self.booking()
        b.action_confirm()
        for role in ('gate_operator','operator','unauthorized'):
            for model in ('gt.dock.reschedule.wizard','gt.dock.cancel.wizard'):
                self.rejected(lambda: self.as_user(self.env[model],role).create({'booking_id':b.id,'reason':'Not authorized'}),AccessError)
