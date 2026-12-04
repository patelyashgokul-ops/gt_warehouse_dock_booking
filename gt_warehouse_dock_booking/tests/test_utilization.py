"""Exact interval-engine fixtures, independent of scheduling validation restrictions."""
from datetime import datetime, timedelta

from odoo.tests import tagged

from .common import DockCase


@tagged('post_install', '-at_install')
class TestUtilization(DockCase):
    def check_capacity(self, *, working=((0,8,12),), occupancy=(), blocks=(), active=True,
                       cutoff=24, expected=(240,0,0), revisions=None, period=(0,24), zone='UTC'):
        dt=lambda h: datetime(2027,1,4)+timedelta(hours=h)
        config=dict(timezone=zone,working=list(working),docks={str(self.both.id):dict(active=active)},
            blocks=[dict(dock_id=self.both.id,start=dt(a).isoformat(' '),end=dt(b).isoformat(' ')) for a,b in blocks])
        History=self.env['gt.dock.capacity.revision']
        rows=History.browse()
        for effective, changes in revisions or [(-24,{})]:
            cfg=dict(config,**changes)
            rows |= History.new(dict(company_id=self.company_a.id,warehouse_id=self.a1.id,effective_at=dt(effective),configuration=cfg))
        bookings=self.env['gt.dock.booking'].browse()
        for left,right in occupancy:
            bookings |= self.env['gt.dock.booking'].new(dict(dock_id=self.both.id,actual_operation_start=dt(left),
                actual_operation_end=dt(right) if right is not None else False,state='in_progress' if right is None else 'departed'))
        ranges={self.a1.id:dict(start=dt(period[0]),end=dt(period[1]),date_from=dt(period[0]).date(),date_to=(dt(period[1])-timedelta(seconds=1)).date(),timezone=zone)}
        result=self.env['gt.dock.dashboard']._capacity(self.both,ranges,bookings,self.env['gt.dock.booking'],rows,dt(cutoff))[0]
        available,occupied,percentage=expected
        self.assertAlmostEqual(result['available_minutes'],available)
        self.assertAlmostEqual(result['occupied_minutes'],occupied)
        if percentage is None:
            self.assertIsNone(result['utilization'])
        else:
            self.assertAlmostEqual(result['utilization'],percentage)
        return result

    def test_available_unoccupied(self): self.check_capacity()
    def test_partial_occupancy(self): self.check_capacity(occupancy=[(9,10)],expected=(240,60,25))
    def test_full_occupancy(self): self.check_capacity(occupancy=[(8,12)],expected=(240,240,100))
    def test_zero_capacity(self): self.check_capacity(working=[],expected=(0,0,None))
    def test_maintenance_subtraction(self): self.check_capacity(blocks=[(10,11)],occupancy=[(9,10.5)],expected=(180,60,100/3))
    def test_multiple_maintenance(self): self.check_capacity(blocks=[(8,9),(10,11)],occupancy=[(8,12)],expected=(120,120,100))
    def test_overlapping_maintenance_union(self): self.check_capacity(blocks=[(8,10),(9,11)],occupancy=[(8,12)],expected=(60,60,100))
    def test_lunch_break(self): self.check_capacity(working=[(0,8,13),(0,14,18)],occupancy=[(12,15)],expected=(540,120,200/9))
    def test_multiple_daily_periods(self): self.check_capacity(working=[(0,8,10),(0,11,12),(0,14,16)],occupancy=[(8,16)],expected=(300,300,100))
    def test_closed_weekday(self): self.check_capacity(working=[(1,8,12)],expected=(0,0,None))
    def test_overnight_split(self): self.check_capacity(working=[(6,22,24),(0,0,6)],occupancy=[(-1,2)],expected=(360,120,100/3))
    def test_midnight_clipping(self): self.check_capacity(working=[(0,0,24)],occupancy=[(-1,1)],expected=(1440,60,100/24))
    def test_occupancy_start_before_period(self): self.check_capacity(occupancy=[(-24,9)],expected=(240,60,25))
    def test_occupancy_end_after_period(self): self.check_capacity(occupancy=[(11,30)],expected=(240,60,25))
    def test_open_occupancy_cutoff(self): self.check_capacity(occupancy=[(10,None)],cutoff=12,expected=(240,120,50))
    def test_partial_current_day(self): self.check_capacity(working=[(0,8,18)],occupancy=[(10,None)],cutoff=12,expected=(240,120,50))
    def test_future_requested_interval(self): self.check_capacity(cutoff=-1,expected=(0,0,None))
    def test_outside_working_occupancy(self):
        row=self.check_capacity(occupancy=[(7.5,9)],expected=(240,60,25))
        self.assertEqual(row['outside_working_minutes'],30)
    def test_maintenance_overlap_occupancy(self):
        row=self.check_capacity(blocks=[(10,11)],occupancy=[(9,10.5)],expected=(180,60,100/3))
        self.assertEqual(row['maintenance_overlap_minutes'],30)
    def test_current_archival_does_not_rewrite_history(self):
        self.both.active=False
        self.check_capacity(occupancy=[(9,10)],expected=(240,60,25))
    def test_historical_activation_change(self):
        self.check_capacity(working=[(0,8,18)],occupancy=[(8,18)],revisions=[(-24,{}),(12,{'docks':{str(self.both.id):dict(active=False)}})],expected=(240,240,100))
    def test_historical_schedule_change(self):
        self.check_capacity(working=[(0,8,18)],occupancy=[(8,18)],revisions=[(-24,{}),(12,{'working':[(0,14,16)]})],expected=(360,360,100))
    def test_historical_maintenance_change(self):
        changed=[dict(dock_id=self.both.id,start='2027-01-04 14:00:00',end='2027-01-04 16:00:00')]
        self.check_capacity(working=[(0,8,18)],occupancy=[(8,18)],revisions=[(-24,{}),(12,{'blocks':changed})],expected=(480,480,100))
    def test_missing_historical_configuration(self): self.check_capacity(revisions=[(25,{})],expected=(0,0,None))
    def test_partial_historical_coverage(self):
        row=self.check_capacity(revisions=[(10,{})],occupancy=[(9,11)],expected=(120,60,None))
        self.assertEqual(row['unknown_capacity_occupancy_minutes'],60)
        self.assertEqual(row['outside_working_minutes'],0)
        self.assertEqual(row['outside_available_minutes'],0)
    def test_duplicate_occupancy_intervals_union(self): self.check_capacity(occupancy=[(8,10),(9,11),(9,11)],expected=(240,180,75))
    def test_adjacent_occupancy(self): self.check_capacity(occupancy=[(8,10),(10,12)],expected=(240,240,100))
    def test_empty_occupancy_interval(self): self.check_capacity(occupancy=[(9,9)],expected=(240,0,0))
    def test_inactive_dock_capacity(self): self.check_capacity(active=False,occupancy=[(9,10)],expected=(0,0,None))
    def test_maintenance_outside_working(self): self.check_capacity(blocks=[(6,7),(13,14)],occupancy=[(9,10)],expected=(240,60,25))
    def test_adjacent_maintenance_half_open(self): self.check_capacity(blocks=[(9,10),(10,11)],occupancy=[(8,9),(11,12)],expected=(120,120,100))
    def test_capacity_before_cutoff_not_future(self): self.check_capacity(working=[(0,8,18)],cutoff=9,occupancy=[(8,None)],expected=(60,60,100))
    def test_normal_worked_example_75_percent(self): self.check_capacity(working=[(0,8,13),(0,14,18)],blocks=[(10,11)],occupancy=[(8,13),(14,16)],expected=(480,360,75))
    def test_historical_timezone_change_preserves_reporting_boundaries(self):
        self.check_capacity(working=[(0,8,18)],occupancy=[(8,18)],revisions=[(-24,{}),(12,{'timezone':'Asia/Kolkata'})],expected=(270,270,100))
