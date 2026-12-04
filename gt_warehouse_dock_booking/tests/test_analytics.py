from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields, Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import DockCase
from ..models.analytics_intervals import merge, intersect, subtract, minutes


@tagged('post_install', '-at_install')
class TestAnalytics(DockCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['gt.dock.schedule.line'].create([
            dict(schedule_id=cls.schedule.id, weekday=str(i), opening_time=0, closing_time=24) for i in range(7)])

    def service(self, role='manager', companies=None):
        return self.as_user(self.env['gt.dock.dashboard'], role, companies)

    def filters(self, **extra):
        return dict(company_id=self.company_a.id, warehouse_ids=[self.a1.id], dock_ids=[self.both.id],
                    preset='custom', date_from='2027-01-04', date_to='2027-01-04', **extra)

    def dashboard(self, filters=None, cutoff='2027-01-05 00:00:00', role='manager'):
        with patch.object(fields.Datetime, 'now', return_value=fields.Datetime.to_datetime(cutoff)):
            return self.service(role).get_dashboard(filters or self.filters())

    def booking(self, dock=None, start='2027-01-04 09:00:00', end='2027-01-04 10:00:00', **extra):
        dock = dock or self.both
        b = self.env['gt.dock.booking'].create(dict(company_id=dock.company_id.id, warehouse_id=dock.warehouse_id.id,
            dock_id=dock.id, planned_start=start, planned_end=end, vehicle_registration='REPORT TEST', operation_type='loading' if dock.operation_type == 'loading' else 'unloading', **extra))
        b.action_confirm()
        return b

    def call(self, b, method, stamp):
        with patch.object(fields.Datetime, 'now', return_value=fields.Datetime.to_datetime(stamp)):
            return getattr(b, method)()

    def completed(self, dock=None):
        b = self.booking(dock=dock)
        self.call(b, 'action_register_arrival', '2027-01-04 08:45:00')
        self.call(b, 'action_start_operation', '2027-01-04 09:05:00')
        self.call(b, 'action_complete_operation', '2027-01-04 10:20:00')
        return b

    def test_finalized_samples_and_open_records(self):
        b = self.completed()
        self.call(b, 'action_register_departure', '2027-01-04 10:35:00')
        waiting = self.booking(dock=self.loading)
        self.call(waiting, 'action_register_arrival', '2027-01-04 09:30:00')
        f = self.filters(); f['dock_ids'] = []
        d = self.dashboard(f)
        p = d['performance']
        self.assertEqual(p['appointments'], 2)
        self.assertEqual(p['waiting']['count'], 1)
        self.assertEqual(p['waiting']['average'], 20)
        self.assertEqual(p['operation']['average'], 75)
        self.assertEqual(p['variance']['average'], 15)
        self.assertEqual(p['turnaround']['average'], 110)
        self.assertEqual(p['post_waiting']['average'], 15)
        self.assertEqual(p['overrun_breaches']['average'], 20)
        self.assertEqual(p['overrun_rate'], 100)
        self.assertEqual(d['snapshot']['waiting_vehicles'], 1)
        self.assertEqual(p['waiting']['total'] + p['operation']['total'] + p['post_waiting']['total'], p['turnaround']['total'])

    def test_zero_durations_remain_samples(self):
        b = self.booking()
        for method in ('action_register_arrival','action_start_operation','action_complete_operation','action_register_departure'):
            self.call(b, method, '2027-01-04 09:00:00')
        p = self.dashboard()['performance']
        self.assertEqual(p['waiting']['count'], 1)
        self.assertEqual(p['waiting']['average'], 0)
        self.assertEqual(p['turnaround']['average'], 0)
        self.assertEqual(p['overrun_rate'], 0)

    def test_empty_samples_are_unavailable(self):
        p = self.dashboard()['performance']
        for key in ('waiting','operation','turnaround','overrun'):
            self.assertEqual(p[key]['count'], 0)
            self.assertIsNone(p[key]['average'])
        self.assertIsNone(p['no_show_rate'])

    def test_no_show_denominator_excludes_unresolved_cancelled(self):
        a = self.booking()
        self.call(a,'action_register_arrival','2027-01-04 09:00:00')
        n = self.booking(dock=self.loading)
        with patch.object(fields.Datetime, 'now', return_value=datetime(2027,1,4,12)):
            n.action_no_show('Verified absence')
        cancelled = self.booking(dock=self.unloading)
        cancelled.action_cancel('Carrier cancellation')
        self.booking(dock=self.unloading, start='2027-01-04 11:00:00', end='2027-01-04 12:00:00')
        f = self.filters(); f['dock_ids'] = []
        p = self.dashboard(f)['performance']
        self.assertEqual((p['no_show'], p['resolved_attendance'], p['no_show_rate']), (1,2,50))

    def test_frozen_policy_not_current_threshold(self):
        b = self.completed()
        self.schedule.write({'waiting_alert_minutes': 10, 'late_arrival_grace_minutes': 0})
        p = self.dashboard()['performance']
        self.assertEqual(p['waiting_breach_count'], 0)
        self.assertEqual(p['late_count'], 0)
        self.assertEqual(p['waiting_breach_samples'], 1)

    def test_missing_policy_excluded_from_rate(self):
        b = self.completed()
        b._operational_write({'policy_captured': False})
        p = self.dashboard()['performance']
        self.assertEqual(p['waiting']['average'], 20)
        self.assertEqual(p['waiting_breach_samples'], 0)
        self.assertIsNone(p['waiting_breach_rate'])
        self.assertEqual(p['missing_policy'], 1)

    def test_late_arrival_distinct_from_waiting_and_start_delay(self):
        b = self.booking()
        self.call(b,'action_register_arrival','2027-01-04 09:35:00')
        self.call(b,'action_start_operation','2027-01-04 09:40:00')
        p = self.dashboard()['performance']
        self.assertEqual(p['waiting']['average'], 5)
        self.assertEqual(p['start_delay']['average'], 40)
        self.assertEqual(p['arrival_delay']['average'], 35)
        self.assertEqual(p['late_rate'], 100)
        self.assertEqual(p['on_time_arrivals'],0)
        self.assertEqual(p['delayed_starts'],1)
        self.assertEqual(p['on_time_starts'],0)
        self.assertEqual(p['start_delay']['maximum'],40)

    def test_rescheduling_counts_appointments_and_events(self):
        b = self.booking()
        for hour in (11,13,15):
            b._reschedule(self.both, datetime(2027,1,4,hour), datetime(2027,1,4,hour+1), 'Requested change', (b.dock_id.id,b.planned_start,b.planned_end,b.reschedule_count))
        p = self.dashboard()['performance']
        self.assertEqual((p['appointments'],p['rescheduled'],p['rescheduling_events']),(1,1,3))

    def test_manager_only_direct_rpc_and_report_models(self):
        for role in ('scheduler','gate_operator','operator','unauthorized'):
            with self.subTest(role=role):
                with self.assertRaises(AccessError): self.service(role).get_dashboard(self.filters())
                with self.assertRaises(AccessError): self.service(role).get_filter_options()
                with self.assertRaises(AccessError): self.as_user(self.env['gt.dock.booking.report'],role).search([])
                with self.assertRaises(AccessError): self.as_user(self.env['gt.dock.report.wizard'],role).create({})
                with self.assertRaises(AccessError):
                    self.as_user(self.env['report.gt_warehouse_dock_booking.operational_report'],role)._get_report_values([1])

    def test_company_and_dock_scope_rejected(self):
        f = self.filters(); f['company_id'] = self.company_b.id
        with self.assertRaises(AccessError): self.dashboard(f)
        f = self.filters(); f['dock_ids'] = [self.other.id]
        with self.assertRaises(AccessError): self.dashboard(f)
        f = self.filters(); f['warehouse_ids'] = [self.b1.id]
        with self.assertRaises(AccessError): self.dashboard(f)
        options = self.service().get_filter_options()
        self.assertNotIn(self.b1.id,[w['id'] for w in options['warehouses']])
        rows = self.as_user(self.env['gt.dock.capacity.revision']).search([])
        self.assertTrue(all(r.company_id == self.company_a for r in rows))

    def test_malformed_and_excessive_ranges(self):
        for extra in ({'domain':[]},{'preset':'bad'},{'grouping':'id desc;DROP TABLE x'},
                      {'date_from':'2027-02-01'},{'date_to':'2029-01-01'}, {'company_id':True},
                      {'dock_ids':['1']},{'operation_type':'both'},{'date_from':'bad'}):
            f = self.filters(); f.update(extra)
            with self.subTest(extra=extra), self.assertRaises((AccessError, ValidationError)): self.dashboard(f)

    def test_drilldown_exact_samples_and_invalid_metric(self):
        b = self.completed()
        f = self.filters()
        with patch.object(fields.Datetime, 'now', return_value=datetime(2027,1,5)):
            action = self.service().get_drilldown(f,'waiting')
            self.assertEqual(action['domain'], [('id','in',[b.id])])
            with self.assertRaises(ValidationError): self.service().get_drilldown(f,'sql')

    def test_current_occupancy_ignores_historical_date(self):
        b = self.booking()
        self.call(b,'action_register_arrival','2027-01-04 09:00:00')
        self.call(b,'action_start_operation','2027-01-04 09:10:00')
        f = self.filters(); f.update(date_from='2027-01-03',date_to='2027-01-03')
        d = self.dashboard(f)
        self.assertEqual(d['performance']['appointments'],0)
        self.assertEqual(d['snapshot']['occupied_docks'],1)
        self.assertEqual(d['snapshot']['active_overruns'],1)

    def test_read_only_invariants_and_reconciliation(self):
        b = self.completed()
        before = (b.state, b.actual_operation_end, len(b.event_ids), self.a1.gt_dock_revision,
                  self.env['gt.dock.capacity.revision'].search_count([]),self.env['gt.dock.notification'].search_count([]))
        d = self.dashboard()
        after = (b.state,b.actual_operation_end,len(b.event_ids),self.a1.gt_dock_revision,
                 self.env['gt.dock.capacity.revision'].search_count([]),self.env['gt.dock.notification'].search_count([]))
        self.assertEqual(before, after)
        self.assertEqual(sum(t['performance']['appointments'] for t in d['trends']),d['performance']['appointments'])
        self.assertEqual(sum(c['performance']['appointments'] for c in d['carriers']),d['performance']['appointments'])
        self.assertEqual(d['carriers'][0]['name'],'Carrier Not Specified')

    def test_sql_report_grain_samples_and_aggregation(self):
        b = self.completed()
        self.env.flush_all()
        Report = self.as_user(self.env['gt.dock.booking.report'])
        rows = Report.search([('booking_id','=',b.id)])
        self.assertEqual(len(rows),1)
        totals = Report._read_group([('booking_id','=',b.id)], [], ['appointment_count:sum','waiting_minutes:sum','waiting_samples:sum'])
        self.assertEqual(totals,[(1,20,1)])
        self.assertEqual(rows.operation_minutes,75)
        self.assertEqual(rows.turnaround_samples,0)
        self.assertEqual(len(b.event_ids),5)

    def test_history_immutable_and_failed_configuration_rolls_back(self):
        History = self.env['gt.dock.capacity.revision']
        row = History.search([('warehouse_id','=',self.a1.id)],limit=1)
        for op in (lambda: row.write({'configuration':{}}),lambda: row.unlink(),lambda: History.create({})):
            with self.assertRaises(AccessError): op()
        count = History.search_count([])
        with self.assertRaises(ValueError):
            self.schedule.write({'timezone':'Bad/Zone'})
        self.assertEqual(History.search_count([]), count)

    def test_history_changes_and_baseline_not_backdated(self):
        History = self.env['gt.dock.capacity.revision']
        before = History.search([('warehouse_id','=',self.a1.id)],order='effective_at desc',limit=1)
        self.schedule.write({'timezone':'Asia/Kolkata'})
        after = History.search([('warehouse_id','=',self.a1.id)],order='effective_at desc',limit=1)
        self.assertGreater(after.effective_at,before.effective_at)
        self.assertEqual(before.configuration['timezone'],'UTC')
        self.assertEqual(after.configuration['timezone'],'Asia/Kolkata')
        f=self.filters();f.update(date_from='2020-01-01',date_to='2020-01-01')
        d=self.dashboard(f)
        self.assertEqual(d['capacity']['coverage'],'incomplete')
        self.assertIsNone(d['capacity']['utilization'])

    def test_interval_union_subtraction_and_adjacency(self):
        dt=lambda h: datetime(2027,1,4)+timedelta(hours=h)
        self.assertEqual(merge([(dt(8),dt(10)),(dt(9),dt(12)),(dt(12),dt(13)),(dt(13),dt(13))]),[(dt(8),dt(13))])
        self.assertEqual(minutes(subtract([(dt(8),dt(13))],[(dt(9),dt(11)),(dt(10),dt(12))])),120)
        self.assertEqual(minutes(intersect([(dt(7.5),dt(9))],[(dt(8),dt(12))])),60)

    def test_partial_current_day_open_occupancy(self):
        self.schedule.line_ids.write({'active':False})
        self.period(opening=8,closing=18)
        b=self.booking(start='2027-01-04 10:00:00',end='2027-01-04 11:00:00')
        self.call(b,'action_register_arrival','2027-01-04 10:00:00')
        self.call(b,'action_start_operation','2027-01-04 10:00:00')
        row=self.dashboard(cutoff='2027-01-04 12:00:00')['docks'][0]
        self.assertEqual(row['available_minutes'],240)
        self.assertEqual(row['occupied_minutes'],120)
        self.assertEqual(row['utilization'],50)

    def test_maintenance_and_outside_working_exact_minutes(self):
        self.schedule.line_ids.write({'active':False})
        self.period(opening=8,closing=12)
        self.env['gt.dock.block'].create(self.block_values(start='2027-01-04 10:00:00',end='2027-01-04 11:00:00'))
        # Historical interval calculation independently exercises a maintenance conflict.
        b=self.env['gt.dock.booking'].new(dict(dock_id=self.both.id, actual_operation_start='2027-01-04 09:00:00',actual_operation_end='2027-01-04 10:30:00'))
        _,docks,_,ranges=self.service()._scope(self.filters(),datetime(2027,1,5))
        history=self.as_user(self.env['gt.dock.capacity.revision']).search([])
        row=self.service()._capacity(docks,ranges,b,self.env['gt.dock.booking'],history,datetime(2027,1,5))[0]
        self.assertEqual(row['configured_minutes'],240)
        self.assertEqual(row['available_minutes'],180)
        self.assertEqual(row['occupied_minutes'],60)
        self.assertEqual(row['maintenance_overlap_minutes'],30)
        self.assertAlmostEqual(row['utilization'],100/3)

    def test_weighted_utilization_not_average_percentages(self):
        rows=[dict(available_minutes=480,occupied_minutes=360,coverage='verified'),dict(available_minutes=240,occupied_minutes=120,coverage='verified')]
        result=self.service()._weighted(rows)
        self.assertEqual(result['occupied_minutes'],480)
        self.assertEqual(result['available_minutes'],720)
        self.assertAlmostEqual(result['utilization'],200/3)
        rows[1]['coverage']='incomplete'
        self.assertIsNone(self.service()._weighted(rows)['utilization'])

    def test_future_capacity_zero_na_percentage(self):
        d=self.dashboard(cutoff='2027-01-03 12:00:00')
        self.assertEqual(d['capacity']['available_minutes'],0)
        self.assertEqual(d['capacity']['occupied_minutes'],0)
        self.assertIsNone(d['capacity']['utilization'])

    def test_closed_day_zero_denominator(self):
        self.schedule.line_ids.write({'active':False})
        d=self.dashboard()
        self.assertEqual(d['capacity']['available_minutes'],0)
        self.assertIsNone(d['capacity']['utilization'])

    def test_dst_elapsed_and_lunch_break(self):
        service=self.service()
        config=dict(timezone='America/New_York',working=[(6,0,24)])
        for left,right,expected in [(datetime(2027,3,14,5),datetime(2027,3,15,4),1380),(datetime(2027,11,7,4),datetime(2027,11,8,5),1500)]:
            self.assertEqual(minutes(service._working(config,left,right)),expected)
        config=dict(timezone='UTC',working=[(0,8,13),(0,14,18)])
        self.assertEqual(minutes(service._working(config,datetime(2027,1,4),datetime(2027,1,5))),540)

    def test_business_filter_preserves_physical_denominator(self):
        self.completed()
        all_data=self.dashboard()
        data=self.dashboard(self.filters(operation_type='loading'))
        self.assertEqual(all_data['capacity']['available_minutes'],data['capacity']['available_minutes'])
        self.assertEqual(data['capacity']['occupied_minutes'],0)
        self.assertEqual(data['capacity_label'],'Selected operation share of dock capacity')

    def test_date_presets_and_timezone_boundaries(self):
        for preset in ('today','yesterday','this_week','last_week','this_month','last_month','last_30_days'):
            f=self.filters();f['preset']=preset
            d=self.dashboard(f)
            self.assertTrue(d['periods'])
        self.schedule.write({'timezone':'Asia/Kolkata'})
        _,_,_,ranges=self.service()._scope(self.filters(),datetime(2027,1,5))
        self.assertEqual(ranges[self.a1.id]['start'],datetime(2027,1,3,18,30))

    def test_report_recomputes_and_rejects_nonowner_or_inactive_company(self):
        b=self.completed()
        Wizard=self.as_user(self.env['gt.dock.report.wizard'])
        w=Wizard.create(dict(company_id=self.company_a.id,warehouse_ids=[Command.set([self.a1.id])],dock_ids=[Command.set([self.both.id])],date_from='2027-01-04',date_to='2027-01-04'))
        with patch.object(fields.Datetime,'now',return_value=datetime(2027,1,5)):
            values=self.as_user(self.env['report.gt_warehouse_dock_booking.operational_report'])._get_report_values(w.ids,{'report':{'appointments':999}})
            self.assertEqual(values['report']['performance']['appointments'],1)
            self.assertEqual(values['report']['performance']['waiting']['average'],20)
            html,_=self.as_user(self.env['ir.actions.report'])._render_qweb_html('gt_warehouse_dock_booking.action_operational_report',w.ids)
            self.assertIn(b.name.encode(),html)
            self.assertIn(b'Warehouse Dock Operational Report',html)

    def test_audited_timestamp_correction_updates_samples(self):
        b=self.completed()
        with patch.object(fields.Datetime,'now',return_value=datetime(2027,1,5)):
            b._apply_correction({'actual_operation_start':'2027-01-04 09:15:00'},'Verified warehouse log',b._correction_snapshot())
        p=self.dashboard()['performance']
        self.assertEqual(p['waiting']['average'],30)
        self.assertEqual(p['operation']['average'],65)
        self.assertEqual(p['waiting_breach_rate'],100)

    def test_mandatory_waiting_turnaround_attendance_fixture(self):
        for index in range(40):
            start=datetime(2027,1,4)+timedelta(hours=index)
            b=self.booking(start=start,end=start+timedelta(minutes=60))
            if index >= 38:
                with patch.object(fields.Datetime,'now',return_value=datetime(2027,1,7)):
                    b.action_no_show('Verified absence')
                continue
            wait=(20,35,10,15)[index%4]
            arrival=start-timedelta(minutes=wait)
            self.call(b,'action_register_arrival',arrival)
            if index < 4:
                self.call(b,'action_start_operation',start)
                self.call(b,'action_complete_operation',start+timedelta(minutes=15))
                self.call(b,'action_register_departure',arrival+timedelta(minutes=(60,90,120,90)[index]))
        f=self.filters();f['date_to']='2027-01-05'
        p=self.dashboard(f,cutoff='2027-01-07 00:00:00')['performance']
        self.assertEqual(p['waiting']['count'],4)
        self.assertEqual(p['waiting']['total'],80)
        self.assertEqual(p['waiting']['average'],20)
        self.assertEqual(p['turnaround']['count'],4)
        self.assertEqual(p['turnaround']['total'],360)
        self.assertEqual(p['turnaround']['average'],90)
        self.assertEqual(p['resolved_attendance'],40)
        self.assertEqual(p['no_show'],2)
        self.assertEqual(p['no_show_rate'],5)

    def test_multiple_picking_links_and_events_do_not_multiply_rows(self):
        t=self.a1.in_type_id
        b=self.env['gt.dock.booking'].create(dict(company_id=self.company_a.id,warehouse_id=self.a1.id,dock_id=self.both.id,
            planned_start='2027-01-04 09:00:00',planned_end='2027-01-04 10:00:00',vehicle_registration='MULTI LINKS'))
        for i in range(3):
            p=self.env['stock.picking'].create(dict(picking_type_id=t.id,location_id=t.default_location_src_id.id,location_dest_id=t.default_location_dest_id.id))
            self.env['gt.dock.booking.picking'].create(dict(booking_id=b.id,picking_id=p.id))
        b.action_confirm()
        self.call(b,'action_register_arrival','2027-01-04 08:45:00')
        self.call(b,'action_start_operation','2027-01-04 09:05:00')
        self.call(b,'action_complete_operation','2027-01-04 10:20:00')
        self.assertGreaterEqual(len(b.event_ids),5)
        self.assertEqual(self.dashboard()['performance']['appointments'],1)
        self.env.flush_all()
        values=self.as_user(self.env['gt.dock.booking.report'])._read_group([('booking_id','=',b.id)],[],['appointment_count:sum','waiting_minutes:sum'])
        self.assertEqual(values,[(1,20)])

    def test_mandatory_weighted_capacity_fixture_from_workflows(self):
        self.schedule.line_ids.write({'active':False})
        self.period(opening=8,closing=18)
        self.env['gt.dock.block'].create(self.block_values(dock=self.both,start='2027-01-04 16:00:00',end='2027-01-04 18:00:00'))
        self.env['gt.dock.block'].create(self.block_values(dock=self.loading,start='2027-01-04 12:00:00',end='2027-01-04 18:00:00'))
        for dock,end in ((self.both,'2027-01-04 14:00:00'),(self.loading,'2027-01-04 10:00:00')):
            b=self.booking(dock=dock,start='2027-01-04 08:00:00',end=end)
            self.call(b,'action_register_arrival','2027-01-04 08:00:00')
            self.call(b,'action_start_operation','2027-01-04 08:00:00')
            self.call(b,'action_complete_operation',end)
        f=self.filters();f['dock_ids']=[self.both.id,self.loading.id]
        d=self.dashboard(f)
        by_dock={r['id']:r for r in d['docks']}
        for dock,den,num,pct in ((self.both,480,360,75),(self.loading,240,120,50)):
            self.assertEqual(by_dock[dock.id]['available_minutes'],den)
            self.assertEqual(by_dock[dock.id]['occupied_minutes'],num)
            self.assertEqual(by_dock[dock.id]['utilization'],pct)
        self.assertEqual(d['capacity']['available_minutes'],720)
        self.assertEqual(d['capacity']['occupied_minutes'],480)
        self.assertAlmostEqual(d['capacity']['utilization'],200/3)
        self.assertEqual(d['warehouses'][0]['capacity'],d['capacity'])
        self.assertEqual(d['trends'][0]['capacity'],d['capacity'])
        by_op={row['name']:row['capacity'] for row in d['operations']}
        self.assertEqual(by_op['loading']['available_minutes'],720)
        self.assertEqual(by_op['loading']['occupied_minutes'],120)
        self.assertEqual(by_op['unloading']['occupied_minutes'],360)
        self.assertAlmostEqual(by_op['loading']['utilization']+by_op['unloading']['utilization'],200/3)
        for grouping in ('week','month'):
            f['grouping']=grouping
            grouped=self.dashboard(f)
            self.assertEqual(sum(r['capacity']['available_minutes'] for r in grouped['trends']),720)
            self.assertEqual(sum(r['capacity']['occupied_minutes'] for r in grouped['trends']),480)
            self.assertAlmostEqual(grouped['trends'][0]['capacity']['utilization'],200/3)

    def test_multiple_warehouse_local_date_cohorts(self):
        schedule=self.env['gt.dock.schedule'].create(dict(company_id=self.company_a.id,warehouse_id=self.a2.id,timezone='Asia/Kolkata'))
        self.env['gt.dock.schedule.line'].create([dict(schedule_id=schedule.id,weekday=str(i),opening_time=0,closing_time=24) for i in range(7)])
        dock=self.make_dock('TZ2',warehouse=self.a2)
        b=self.booking(dock=dock,start='2027-01-03 20:00:00',end='2027-01-03 21:00:00')
        a=self.booking(start='2027-01-04 01:00:00',end='2027-01-04 02:00:00')
        f=self.filters();f.update(warehouse_ids=[self.a1.id,self.a2.id],dock_ids=[self.both.id,dock.id])
        d=self.dashboard(f)
        self.assertEqual({r['id'] for r in d['details']},{a.id,b.id})
        self.assertEqual(d['performance']['appointments'],2)
        self.assertEqual(len(d['periods']),2)
        self.assertEqual(sum(w['performance']['appointments'] for w in d['warehouses']),2)

    def test_all_card_drilldowns_are_bounded_authorized_actions(self):
        self.completed()
        for metric in ('active_docks','occupied_docks','available_docks','blocked_docks','outside_working_docks',
                       'waiting_vehicles','excessive_waiting','active_overruns','no_show_candidates','overdue_not_started',
                       'awaiting_departure','live_loading','live_unloading','scheduled','walk_in','loading','unloading',
                       'confirmed','arrived','in_progress','operations_completed','vehicles_departed','cancelled','no_show',
                       'rescheduled','rescheduling_events'):
            with self.subTest(metric=metric), patch.object(fields.Datetime,'now',return_value=datetime(2027,1,5)):
                action=self.service().get_drilldown(self.filters(),metric)
                self.assertEqual(action['type'],'ir.actions.act_window')
                self.assertEqual(action['views'],[(False,'list'),(False,'form')])
                self.assertTrue(action['domain'])

    def test_report_preserves_state_and_preset_filters(self):
        wizard=self.as_user(self.env['gt.dock.report.wizard']).create(dict(company_id=self.company_a.id,
            warehouse_ids=[Command.set([self.a1.id])],preset='last_week',state='departed'))
        self.assertEqual(wizard._filters()['preset'],'last_week')
        self.assertEqual(wizard._filters()['state'],'departed')

    def test_real_company_contexts_report_export_and_rendering(self):
        b=self.completed()
        self.env.flush_all()
        Report=self.env['gt.dock.booking.report']
        manager=self.users['manager']
        export_group=self.env.ref('base.group_allow_export')
        manager.write({'group_ids':[Command.link(export_group.id)]})
        self.users['scheduler'].write({'group_ids':[Command.link(export_group.id)]})
        a=Report.with_user(manager).with_context(allowed_company_ids=[self.company_a.id])
        both=Report.with_user(manager).with_context(allowed_company_ids=[self.company_a.id,self.company_b.id])
        only_b=Report.with_user(manager).with_context(allowed_company_ids=[self.company_b.id])
        self.assertIn(b.id,a.search([]).ids)
        self.assertIn(b.id,both.search([]).ids)
        self.assertNotIn(b.id,only_b.search([]).ids)
        self.assertEqual(a.browse(b.id).export_data(['booking_id','waiting_minutes'])['datas'][0][1],20)
        with self.assertRaises(AccessError): only_b.browse(b.id).export_data(['waiting_minutes'])
        scheduler=self.as_user(Report,'scheduler')
        with self.assertRaises(AccessError): scheduler.browse(b.id).export_data(['waiting_minutes'])
        w=self.as_user(self.env['gt.dock.report.wizard']).create(dict(company_id=self.company_a.id,
            warehouse_ids=[Command.set([self.a1.id])],date_from='2027-01-04',date_to='2027-01-04'))
        render=self.env['report.gt_warehouse_dock_booking.operational_report'].with_user(manager).with_context(allowed_company_ids=[self.company_b.id])
        with self.assertRaises(AccessError): render._get_report_values(w.ids)
        options=self.env['gt.dock.dashboard'].with_user(manager).with_context(allowed_company_ids=[self.company_b.id]).get_filter_options()
        self.assertNotIn(self.a1.id,[row['id'] for row in options['warehouses']])

    def test_invalid_historical_pair_disclosed_without_zero_sample(self):
        from ..models.analytics_intervals import ratio
        b=self.env['gt.dock.booking'].new(dict(planned_start='2027-01-04 09:00:00',planned_end='2027-01-04 10:00:00',
            actual_arrival='2027-01-04 09:30:00',actual_operation_start='2027-01-04 09:00:00'))
        sample=self.service()._samples(b)[b.id]
        self.assertIsNone(sample['waiting'])
        self.assertEqual(sample['invalid_durations'],1)
        self.assertIsNone(ratio(0,0))

    def test_public_filter_types_are_validated(self):
        for key in ('preset','grouping','operation_type','booking_type','state','date_from','date_to'):
            f=self.filters();f[key]={'unexpected':'object'}
            with self.subTest(key=key),self.assertRaises(ValidationError): self.dashboard(f)
