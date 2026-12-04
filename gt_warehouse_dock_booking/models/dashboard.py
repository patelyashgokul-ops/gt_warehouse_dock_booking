from collections import defaultdict
from datetime import datetime, time, timedelta

import pytz
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .analytics_intervals import merge, intersect, subtract, minutes, ratio
from .booking import ROLES


def stats(values):
    values = [v for v in values if v is not None]
    return dict(count=len(values), total=sum(values), average=sum(values) / len(values) if values else None,
                minimum=min(values) if values else None, maximum=max(values) if values else None)


class DockDashboard(models.AbstractModel):
    _name = 'gt.dock.dashboard'
    _description = 'Authorized Warehouse Dock Analytics'

    def _authorize(self):
        if not self.env.su and not self.env.user.has_group(ROLES + 'group_dock_manager'):
            raise AccessError('Only Dock Managers may access management analytics.')
        self.env['gt.dock.booking'].check_access('read')

    @api.model
    def get_filter_options(self):
        self._authorize()
        warehouses = self.env['stock.warehouse'].search([('company_id', 'in', self.env.companies.ids)])
        docks = self.env['gt.dock.door'].with_context(active_test=False).search([('warehouse_id', 'in', warehouses.ids)])
        warehouses = warehouses.filtered(lambda w: w.id in set(docks.warehouse_id.ids))
        Booking = self.env['gt.dock.booking']
        domain = [('company_id', 'in', self.env.companies.ids)]
        carriers = Booking._read_group(domain + [('carrier_id', '!=', False)], ['carrier_id'], [], limit=1000)
        users = Booking._read_group(domain + [('responsible_user_id', '!=', False)], ['responsible_user_id'], [], limit=1000)
        return dict(company_id=self.env.company.id,
            companies=[dict(id=c.id, name=c.display_name) for c in self.env.companies],
            warehouses=[dict(id=w.id, name=w.display_name, company_id=w.company_id.id) for w in warehouses],
            docks=[dict(id=d.id, name=d.code, warehouse_id=d.warehouse_id.id) for d in docks],
            carriers=[dict(id=c.id, name=c.display_name) for (c,) in carriers],
            users=[dict(id=u.id, name=u.display_name) for (u,) in users], options_limit=1000)

    def _scope(self, filters, cutoff):
        self._authorize()
        allowed = {'company_id', 'warehouse_ids', 'dock_ids', 'date_from', 'date_to', 'preset',
                   'operation_type', 'booking_type', 'carrier_id', 'responsible_user_id', 'state', 'grouping'}
        if not isinstance(filters, dict) or set(filters) - allowed:
            raise ValidationError('Unsupported reporting filters.')
        for key in ('date_from','date_to','preset','grouping','operation_type','booking_type','state'):
            if filters.get(key) and not isinstance(filters[key], str):
                raise ValidationError('Reporting dates and selections must be text values.')
        if filters.get('preset') == 'custom':
            try:
                start_date, end_date = (fields.Date.to_date(filters.get(k)) for k in ('date_from','date_to'))
            except (TypeError,ValueError):
                raise ValidationError('Supply valid start and end dates.')
            if not start_date or not end_date or not 0 <= (end_date-start_date).days < 366:
                raise ValidationError('Reporting range must contain 1–366 calendar days.')
        company = filters.get('company_id', self.env.company.id)
        if type(company) is not int or company not in self.env.companies.ids:
            raise AccessError('Select an active authorized company.')
        domain = [('company_id', '=', company)]
        def selected(model, key, extra):
            ids = filters.get(key, [])
            if not isinstance(ids, list) or len(ids) > 500 or any(type(i) is not int or i <= 0 for i in ids):
                raise ValidationError('Invalid reporting identifiers.')
            records = self.env[model].with_context(active_test=False).search(extra + ([('id', 'in', ids)] if ids else []))
            if ids and set(records.ids) != set(ids):
                raise AccessError('Invalid or inaccessible reporting scope.')
            return records
        whs = selected('stock.warehouse', 'warehouse_ids', domain)
        if not filters.get('warehouse_ids'):
            configured = self.env['gt.dock.door'].with_context(active_test=False).search(domain).warehouse_id
            whs = whs & configured
        docks = selected('gt.dock.door', 'dock_ids', domain + [('warehouse_id', 'in', whs.ids)])
        if len(docks) > 500:
            raise ValidationError('Limit reports to 500 physical docks.')
        for name, choices in [('operation_type', ('loading', 'unloading')), ('booking_type', ('scheduled', 'walk_in')),
                              ('state', tuple(dict(self.env['gt.dock.booking']._fields['state'].selection))),
                              ('grouping', ('day', 'week', 'month'))]:
            if filters.get(name) and filters[name] not in choices:
                raise ValidationError('Invalid reporting selection.')
        base = domain + [('warehouse_id', 'in', whs.ids), ('dock_id', 'in', docks.ids)]
        for name, model in [('carrier_id', 'res.partner'), ('responsible_user_id', 'res.users')]:
            value = filters.get(name)
            if value:
                if type(value) is not int or value <= 0:
                    raise ValidationError('Invalid reporting identifier.')
                record = self.env[model].browse(value).exists()
                if not record:
                    raise AccessError('Invalid or inaccessible reporting scope.')
                record.check_access('read')
                if (name == 'carrier_id' and record.company_id and record.company_id.id != company) or (
                        name == 'responsible_user_id' and company not in record.company_ids.ids):
                    raise AccessError('Invalid or inaccessible reporting scope.')
                # Prevent unrelated identities being probed through analytical filters.
                if not self.env['gt.dock.booking'].search_count(domain + [(name, '=', value)]):
                    raise AccessError('Invalid or inaccessible reporting scope.')
        for name in ('operation_type', 'booking_type', 'carrier_id', 'responsible_user_id', 'state'):
            if filters.get(name):
                base.append((name, '=', filters[name]))
        schedules = self.env['gt.dock.schedule'].with_context(active_test=False).search([('warehouse_id', 'in', whs.ids)])
        timezones = {s.warehouse_id.id: s.timezone for s in schedules}
        ranges = {}
        preset = filters.get('preset', 'today')
        if preset not in ('today', 'yesterday', 'this_week', 'last_week', 'this_month', 'last_month', 'last_30_days', 'custom'):
            raise ValidationError('Invalid date preset.')
        for wh in whs:
            zone = timezones.get(wh.id, 'UTC')
            today = pytz.UTC.localize(cutoff).astimezone(pytz.timezone(zone)).date()
            left = right = today
            if preset == 'custom':
                try:
                    left, right = (fields.Date.to_date(filters.get(k)) for k in ('date_from', 'date_to'))
                except (ValueError, TypeError):
                    raise ValidationError('Supply valid start and end dates.')
                if not left or not right:
                    raise ValidationError('Supply valid start and end dates.')
            elif preset == 'yesterday':
                left = right = today - timedelta(days=1)
            elif preset in ('this_week', 'last_week'):
                left = today - timedelta(days=today.weekday() + (7 if preset == 'last_week' else 0))
                right = left + timedelta(days=6)
            elif preset in ('this_month', 'last_month'):
                left = today.replace(day=1)
                if preset == 'last_month':
                    left = (left - timedelta(days=1)).replace(day=1)
                right = (left.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            elif preset == 'last_30_days':
                left = today - timedelta(days=29)
            if right < left or (right - left).days >= 366:
                raise ValidationError('Reporting range must contain 1–366 calendar days.')
            start, end = self._local_range(left, right, zone)
            ranges[wh.id] = dict(start=start, end=end, date_from=left, date_to=right, timezone=zone)
        return whs, docks, base, ranges

    def _local_range(self, left, right, zone):
        tz = pytz.timezone(zone)
        try:
            return tuple(tz.localize(datetime.combine(d, time()), is_dst=None).astimezone(pytz.UTC).replace(tzinfo=None)
                         for d in (left, right + timedelta(days=1)))
        except (pytz.AmbiguousTimeError, pytz.NonExistentTimeError):
            raise ValidationError('The local midnight boundary is ambiguous or nonexistent. Select different dates.')

    def _bounded(self, model, domain, limit=10000, **kwargs):
        records = self.env[model].search(domain, limit=limit + 1, **kwargs)
        if len(records) > limit:
            raise ValidationError('Report is too large. Narrow the dates or warehouse scope.')
        return records

    def _samples(self, bookings):
        result = {}
        def elapsed(a, b):
            return (b - a).total_seconds() / 60 if a and b and b >= a else None
        for b in bookings:
            wait = elapsed(b.actual_arrival, b.actual_operation_start)
            operation = elapsed(b.actual_operation_start, b.actual_operation_end)
            turnaround = elapsed(b.actual_arrival, b.actual_departure)
            planned = elapsed(b.planned_start, b.planned_end)
            late_delay = max(0, (b.actual_arrival - b.planned_start).total_seconds() / 60) if b.actual_arrival else None
            start_delay = max(0, (b.actual_operation_start - b.planned_start).total_seconds() / 60) if b.actual_operation_start else None
            overrun = max(0, (b.actual_operation_end - b.planned_end).total_seconds() / 60) if operation is not None else None
            result[b.id] = dict(waiting=wait, operation=operation, turnaround=turnaround, planned=planned,
                invalid_durations=sum(bool(a and z and z < a) for a,z in (
                    (b.actual_arrival,b.actual_operation_start),(b.actual_operation_start,b.actual_operation_end),
                    (b.actual_arrival,b.actual_departure),(b.actual_operation_end,b.actual_departure))),
                paired_planned=planned if operation is not None else None,
                variance=operation - planned if operation is not None and planned is not None else None,
                post_waiting=elapsed(b.actual_operation_end, b.actual_departure), arrival_delay=late_delay, start_delay=start_delay,
                overrun=overrun, late=(late_delay > b.effective_late_grace) if late_delay is not None and b.policy_captured else None,
                waiting_breach=(wait >= b.effective_waiting_threshold) if wait is not None and b.policy_captured else None)
        return result

    def _aggregate(self, bookings, samples):
        result = dict(appointments=len(bookings), rescheduled=len(bookings.filtered('reschedule_count')),
                      rescheduling_events=sum(bookings.mapped('reschedule_count')),
                      invalid_durations=sum(samples[b.id]['invalid_durations'] for b in bookings))
        for name in ('waiting', 'operation', 'turnaround', 'planned', 'paired_planned', 'variance', 'post_waiting',
                     'arrival_delay', 'start_delay', 'overrun'):
            result[name] = stats([samples[b.id][name] for b in bookings])
        for state in dict(bookings._fields['state'].selection):
            result[state] = len(bookings.filtered(lambda b: b.state == state))
        for name in ('loading', 'unloading', 'scheduled', 'walk_in'):
            result[name] = len(bookings.filtered(lambda b: b.operation_type == name or b.booking_type == name))
        result['operations_completed'] = result['operation']['count']
        result['vehicles_departed'] = result['turnaround']['count']
        result['late_samples'] = sum(samples[b.id]['late'] is not None for b in bookings)
        result['late_count'] = sum(samples[b.id]['late'] is True for b in bookings)
        result['on_time_arrivals'] = result['late_samples'] - result['late_count']
        result['delayed_starts'] = sum((samples[b.id]['start_delay'] or 0) > 0 for b in bookings)
        result['on_time_starts'] = result['start_delay']['count'] - result['delayed_starts']
        result['late_rate'] = ratio(result['late_count'], result['late_samples'])
        result['waiting_breach_samples'] = sum(samples[b.id]['waiting_breach'] is not None for b in bookings)
        result['waiting_breach_count'] = sum(samples[b.id]['waiting_breach'] is True for b in bookings)
        result['waiting_breach_rate'] = ratio(result['waiting_breach_count'], result['waiting_breach_samples'])
        result['resolved_attendance'] = len(bookings.filtered(lambda b: bool(b.actual_arrival) or b.state == 'no_show'))
        result['no_show_rate'] = ratio(result['no_show'], result['resolved_attendance'])
        breaches = [samples[b.id]['overrun'] for b in bookings if (samples[b.id]['overrun'] or 0) > 0]
        result['overrun_breaches'] = stats(breaches)
        result['overrun_rate'] = ratio(len(breaches), result['operation']['count'])
        result['missing_policy'] = len(bookings.filtered(lambda b: not b.policy_captured))
        result['loading_duration'] = stats([samples[b.id]['operation'] for b in bookings if b.operation_type == 'loading'])
        result['unloading_duration'] = stats([samples[b.id]['operation'] for b in bookings if b.operation_type == 'unloading'])
        return result

    def _working(self, config, start, end):
        if not config.get('timezone') or start >= end:
            return []
        tz = pytz.timezone(config['timezone'])
        day = pytz.UTC.localize(start).astimezone(tz).date()
        last = pytz.UTC.localize(end).astimezone(tz).date()
        result = []
        while day <= last:
            for weekday, opening, closing in config['working']:
                if weekday != day.weekday():
                    continue
                try:
                    bounds = [tz.localize(datetime.combine(day, time()) + timedelta(minutes=round(h * 60)), is_dst=None)
                              .astimezone(pytz.UTC).replace(tzinfo=None) for h in (opening, closing)]
                except (pytz.AmbiguousTimeError, pytz.NonExistentTimeError):
                    continue
                result.extend(intersect([tuple(bounds)], [(start, end)]))
            day += timedelta(days=1)
        return merge(result)

    def _capacity(self, docks, ranges, occupancy, planned, revisions, cutoff):
        rows = []
        actual_by_dock, planned_by_dock, history_by_warehouse = defaultdict(list), defaultdict(list), defaultdict(list)
        for b in occupancy:
            actual_by_dock[b.dock_id.id].append((b.actual_operation_start, b.actual_operation_end or cutoff))
        for b in planned:
            if b.state not in ('cancelled', 'no_show', 'draft'):
                planned_by_dock[b.dock_id.id].append((b.planned_start, b.planned_end))
        for revision in revisions.sorted('effective_at'):
            history_by_warehouse[revision.warehouse_id.id].append(revision)
        occupied_now = set(occupancy.filtered(lambda b: b.state == 'in_progress').dock_id.ids)
        for dock in docks:
            period = ranges[dock.warehouse_id.id]
            requested = [(period['start'], min(period['end'], cutoff))]
            history = history_by_warehouse[dock.warehouse_id.id]
            working, blocked, covered = [], [], []
            for index, revision in enumerate(history):
                cfg = revision.configuration
                # Report boundaries use each warehouse's selected local-date scope;
                # historical working hours use the timezone frozen in the revision.
                if not cfg.get('timezone'):
                    continue
                a, b = period['start'], period['end']
                next_at = history[index + 1].effective_at if index + 1 < len(history) else cutoff
                windows = intersect([(a, min(b, cutoff))], [(revision.effective_at, next_at)])
                covered.extend(windows)
                state = cfg['docks'].get(str(dock.id))
                if not state or not state['active']:
                    continue
                for left, right in windows:
                    working.extend(self._working(cfg, left, right))
                    for block in cfg['blocks']:
                        if block['dock_id'] == dock.id:
                            blocked.extend(intersect([(fields.Datetime.to_datetime(block['start']), fields.Datetime.to_datetime(block['end']))], [(left, right)]))
            available = subtract(working, blocked)
            actual = merge(actual_by_dock[dock.id])
            actual = intersect(actual, requested)
            known_actual = intersect(actual, covered)
            booked = planned_by_dock[dock.id]
            occupied = minutes(intersect(actual, available))
            denominator = minutes(available)
            # Coverage uses current attribution boundaries, plus effective windows above.
            complete = not subtract(requested, covered)
            rows.append(dict(id=dock.id, dock=dock.code, warehouse_id=dock.warehouse_id.id,
                warehouse=dock.warehouse_id.display_name, operation_type=dock.operation_type,
                configured_minutes=minutes(working), maintenance_minutes=minutes(intersect(working, blocked)),
                available_minutes=denominator, occupied_minutes=occupied,
                planned_minutes=minutes(intersect(booked, available)),
                total_actual_minutes=minutes(actual), unknown_capacity_occupancy_minutes=minutes(subtract(actual, covered)),
                outside_working_minutes=minutes(subtract(known_actual, working)),
                maintenance_overlap_minutes=minutes(intersect(actual, blocked)),
                outside_available_minutes=minutes(subtract(known_actual, available)),
                utilization=ratio(occupied, denominator) if complete else None, coverage='verified' if complete else 'incomplete',
                occupied_now=dock.id in occupied_now))
        return rows

    def _weighted(self, rows):
        available = sum(r['available_minutes'] for r in rows)
        occupied = sum(r['occupied_minutes'] for r in rows)
        complete = all(r['coverage'] == 'verified' for r in rows)
        return dict(available_minutes=available, occupied_minutes=occupied,
                    utilization=ratio(occupied, available) if complete else None,
                    coverage='verified' if complete else 'incomplete')

    @api.model
    def get_dashboard(self, filters):
        return self._dashboard(filters, fields.Datetime.now())

    def _dashboard(self, filters, cutoff):
        whs, docks, base, ranges = self._scope(filters, cutoff)
        Booking = self.env['gt.dock.booking']
        cohort = Booking.browse()
        for wh in whs:
            r = ranges[wh.id]
            cohort |= self._bounded('gt.dock.booking', base + [('warehouse_id', '=', wh.id),
                ('confirmation_datetime', '!=', False), ('planned_start', '>=', r['start']), ('planned_start', '<', r['end'])])
        if len(cohort) > 10000:
            raise ValidationError('Report is too large. Narrow the scope.')
        samples = self._samples(cohort)
        live = self._bounded('gt.dock.booking', base + [('state', 'in', ('confirmed', 'arrived', 'in_progress', 'operation_completed'))])
        metrics = live._operational_metrics_at(cutoff)
        # Physical occupancy is deliberately independent of appointment business filters.
        physical = self._bounded('gt.dock.booking', [('dock_id', 'in', docks.ids), ('state', '=', 'in_progress')])
        blocks = self._bounded('gt.dock.block', [('dock_id', 'in', docks.ids), ('start_datetime', '<=', cutoff), ('end_datetime', '>', cutoff)])
        schedules = self.env['gt.dock.schedule'].search([('warehouse_id', 'in', whs.ids)])
        schedule_map = {s.warehouse_id.id: s for s in schedules}
        active = docks.filtered('active')
        outside = active.filtered(lambda d: d.warehouse_id.id not in schedule_map or not schedule_map[d.warehouse_id.id].covers_interval(cutoff, cutoff + timedelta(microseconds=1)))
        occupied_ids, blocked_ids = set(physical.dock_id.ids), set(blocks.dock_id.ids)
        snapshot = dict(active_docks=len(active), occupied_docks=len(occupied_ids), blocked_docks=len(set(active.ids) & blocked_ids),
            outside_working_docks=len(outside), available_docks=len(set(active.ids) - occupied_ids - blocked_ids - set(outside.ids)),
            waiting_vehicles=len(live.filtered(lambda b: b.state == 'arrived')),
            loading=len(live.filtered(lambda b: b.state == 'in_progress' and b.operation_type == 'loading')),
            unloading=len(live.filtered(lambda b: b.state == 'in_progress' and b.operation_type == 'unloading')),
            awaiting_departure=len(live.filtered(lambda b: b.state == 'operation_completed')))
        for key, metric in [('excessive_waiting', 'is_excessive_waiting'), ('active_overruns', 'is_dock_overrun'),
                            ('no_show_candidates', 'is_no_show_candidate'), ('overdue_not_started', 'is_overdue_not_started')]:
            snapshot[key] = sum(m[metric] for m in metrics.values())
        for key, metric in [('waiting', 'live_waiting_minutes'), ('operation', 'live_operation_minutes'), ('premises', 'live_premises_minutes')]:
            snapshot[key] = stats([m[metric] for m in metrics.values()])
        exceptions = [dict(id=b.id, booking=b.name, vehicle=b.vehicle_registration, warehouse=b.warehouse_id.display_name,
            dock=b.dock_id.code, responsible=b.responsible_user_id.display_name, state=b.state, operation_type=b.operation_type,
            conditions=metrics[b.id]['operational_exceptions'], codes=metrics[b.id]['exception_codes'], waiting=metrics[b.id]['live_waiting_minutes'],
            overrun=metrics[b.id]['live_overrun_minutes']) for b in live if metrics[b.id]['has_operational_exception']]
        revisions = self._bounded('gt.dock.capacity.revision', [('warehouse_id', 'in', whs.ids), ('effective_at', '<=', cutoff)], limit=20000)
        if ranges:
            earliest = min(r['start'] for r in ranges.values()) - timedelta(days=2)
            latest = min(max(r['end'] for r in ranges.values()), cutoff)
            occupancy = self._bounded('gt.dock.booking', base + [('actual_operation_start', '<', latest),
                ('actual_operation_start', '!=', False), '|', ('actual_operation_end', '>', earliest), ('state', '=', 'in_progress')])
            planned = self._bounded('gt.dock.booking', base + [('confirmation_datetime', '!=', False), ('planned_start', '<', latest), ('planned_end', '>', earliest)])
        else:
            occupancy = planned = Booking.browse()
        capacity = self._capacity(docks, ranges, occupancy, planned, revisions, cutoff)
        for row in capacity:
            row['occupied_now'] = row['id'] in occupied_ids
            row['active'] = row['id'] in set(active.ids)
            row['blocked_now'] = row['id'] in blocked_ids
            row['outside_working_now'] = row['id'] in set(outside.ids)
            row['available_now'] = row['active'] and not (row['occupied_now'] or row['blocked_now'] or row['outside_working_now'])
            row['performance'] = self._aggregate(cohort.filtered(lambda b: b.dock_id.id == row['id']), samples)
        warehouses = [dict(id=w.id, name=w.display_name, active_docks=len(active.filtered(lambda d: d.warehouse_id == w)),
            performance=self._aggregate(cohort.filtered(lambda b: b.warehouse_id == w), samples),
            capacity=self._weighted([r for r in capacity if r['warehouse_id'] == w.id])) for w in whs]
        carriers = []
        for carrier_id in sorted(set(cohort.mapped('carrier_id').ids) | ({0} if any(not b.carrier_id for b in cohort) else set())):
            subset = cohort.filtered(lambda b: (b.carrier_id.id or 0) == carrier_id)
            carriers.append(dict(id=carrier_id, name=subset[0].carrier_id.display_name if carrier_id else 'Carrier Not Specified',
                                 performance=self._aggregate(subset, samples)))
        grouping = filters.get('grouping') or 'day'
        def bucket(day):
            return day.replace(day=1) if grouping == 'month' else day - timedelta(days=day.weekday()) if grouping == 'week' else day
        trend_records, trend_ranges = defaultdict(lambda: Booking.browse()), defaultdict(dict)
        for b in cohort:
            day = pytz.UTC.localize(b.planned_start).astimezone(pytz.timezone(ranges[b.warehouse_id.id]['timezone'])).date()
            trend_records[str(bucket(day))] |= b
        for wh_id, r in ranges.items():
            day = r['date_from']
            while day <= r['date_to']:
                key = str(bucket(day))
                if wh_id not in trend_ranges[key]:
                    trend_ranges[key][wh_id] = dict(r, date_from=day, date_to=day)
                trend_ranges[key][wh_id]['date_to'] = day
                day += timedelta(days=1)
        trends = []
        for key, scopes in sorted(trend_ranges.items()):
            for r in scopes.values():
                r['start'], r['end'] = self._local_range(r['date_from'], r['date_to'], r['timezone'])
            rows = self._capacity(docks.filtered(lambda d: d.warehouse_id.id in scopes), scopes, occupancy, planned, revisions, cutoff)
            trends.append(dict(period=key, performance=self._aggregate(trend_records[key], samples), capacity=self._weighted(rows)))
        operations = []
        for op in ('loading', 'unloading'):
            op_rows = self._capacity(docks, ranges, occupancy.filtered(lambda b: b.operation_type == op),
                planned.filtered(lambda b: b.operation_type == op), revisions, cutoff)
            operations.append(dict(name=op, performance=self._aggregate(cohort.filtered(lambda b: b.operation_type == op), samples),
                                   capacity=self._weighted(op_rows)))
        share = any(filters.get(k) for k in ('operation_type', 'booking_type', 'carrier_id', 'responsible_user_id', 'state'))
        details = [dict(id=b.id, booking=b.name, vehicle=b.vehicle_registration, carrier=b.carrier_id.display_name or 'Carrier Not Specified',
            dock=b.dock_id.code, warehouse=b.warehouse_id.display_name, state=b.state, operation_type=b.operation_type,
            booking_type=b.booking_type, reschedule_count=b.reschedule_count,
            planned_start=fields.Datetime.to_string(b.planned_start), planned_end=fields.Datetime.to_string(b.planned_end),
            **{k: fields.Datetime.to_string(b[k]) if b[k] else None for k in ('actual_arrival', 'actual_operation_start', 'actual_operation_end', 'actual_departure')},
            **samples[b.id]) for b in cohort]
        failed = self.env['gt.dock.notification'].search_count([('company_id', '=', filters.get('company_id', self.env.company.id)),
            ('booking_id.warehouse_id', 'in', whs.ids), ('booking_id.dock_id', 'in', docks.ids), ('state', '=', 'failed')])
        filter_labels = []
        for key in ('operation_type','booking_type','state'):
            if filters.get(key):
                filter_labels.append(key.replace('_',' ').title() + ': ' + filters[key].replace('_',' ').title())
        for key, model in (('carrier_id','res.partner'),('responsible_user_id','res.users')):
            if filters.get(key):
                filter_labels.append(('Carrier' if key == 'carrier_id' else 'Responsible user') + ': ' + self.env[model].browse(filters[key]).display_name)
        filter_labels.append('Docks: ' + (', '.join(docks.mapped('code')) if filters.get('dock_ids') else 'All in selected warehouses'))
        return dict(cutoff=fields.Datetime.to_string(cutoff), filters=filters, filter_labels=' · '.join(filter_labels), company=self.env['res.company'].browse(filters.get('company_id', self.env.company.id)).display_name,
            timezone_policy='Dates use each warehouse configured timezone; historical working hours use effective revision timezones; detail timestamps are UTC.',
            periods=[dict(warehouse=w.display_name, **{k: str(v) for k, v in ranges[w.id].items()}) for w in whs],
            capacity_label='Selected operation share of dock capacity' if share else 'Actual physical dock utilization',
            snapshot=snapshot, performance=self._aggregate(cohort, samples), capacity=self._weighted(capacity), docks=capacity,
            warehouses=warehouses, carriers=carriers, operations=operations,
            trends=trends, exceptions=exceptions, notification_failures=failed, details=details,
            coverage_warning='Capacity before the first effective configuration revision is unknown. Incomplete full-period utilization is N/A; minute totals cover verified subperiods only.')

    @api.model
    def get_drilldown(self, filters, metric):
        if not isinstance(metric, str):
            raise ValidationError('Invalid KPI identifier.')
        cutoff = fields.Datetime.now()
        data = self._dashboard(filters, cutoff)
        samples = {'appointments': lambda r: True, 'waiting': lambda r: r['waiting'] is not None,
            'operation': lambda r: r['operation'] is not None, 'turnaround': lambda r: r['turnaround'] is not None,
            'late': lambda r: r['late'] is True, 'no_show': lambda r: r['state'] == 'no_show',
            'overrun': lambda r: (r['overrun'] or 0) > 0}
        if metric in ('loading','unloading','scheduled','walk_in'):
            samples[metric] = lambda r: r['operation_type'] == metric or r['booking_type'] == metric
        if metric in ('rescheduled','rescheduling_events'):
            samples[metric] = lambda r: r['reschedule_count'] > 0
        states = ('confirmed', 'arrived', 'in_progress', 'cancelled', 'no_show')
        if metric in states:
            samples[metric] = lambda r: r['state'] == metric
        if metric in ('operations_completed', 'vehicles_departed'):
            field = 'operation' if metric == 'operations_completed' else 'turnaround'
            samples[metric] = lambda r: r[field] is not None
        live_kpis = {'waiting_vehicles': lambda r: 'vehicle_waiting' in r['codes'],
                     'excessive_waiting': lambda r: 'excessive_waiting' in r['codes'],
                     'active_overruns': lambda r: (r['overrun'] or 0) > 0,
                     'no_show_candidates': lambda r: 'no_show_candidate' in r['codes'],
                     'overdue_not_started': lambda r: 'planned_slot_expired' in r['codes'],
                     'awaiting_departure': lambda r: r['state'] == 'operation_completed'}
        # In-progress operations without an exception must also contribute to live operation drill-downs.
        if metric in ('live_loading','live_unloading'):
            _, _, base, _ = self._scope(filters, cutoff)
            records = self._bounded('gt.dock.booking', base + [('state','=','in_progress'),('operation_type','=',metric.removeprefix('live_'))])
            return dict(type='ir.actions.act_window',name='Active operations — refreshed current truth',res_model='gt.dock.booking',
                        view_mode='list,form',views=[(False,'list'),(False,'form')],domain=[('id','in',records.ids)])
        physical_kpis = {'active_docks':'active','occupied_docks':'occupied_now','available_docks':'available_now',
                         'blocked_docks':'blocked_now','outside_working_docks':'outside_working_now'}
        if metric in physical_kpis:
            field = physical_kpis[metric]
            ids = [r['id'] for r in data['docks'] if r[field] and (r['active'] or metric == 'occupied_docks')]
            return dict(type='ir.actions.act_window',name='Physical docks — current refreshed conditions',res_model='gt.dock.door',
                        view_mode='list,form',views=[(False,'list'),(False,'form')],domain=[('id','in',ids)],context={'active_test':False})
        if metric in samples:
            ids = [r['id'] for r in data['details'] if samples[metric](r)]
            if metric == 'rescheduling_events':
                return dict(type='ir.actions.act_window',name='Rescheduling events for selected appointment cohort',res_model='gt.dock.event',
                            view_mode='list,form',views=[(False,'list'),(False,'form')],domain=[('booking_id','in',ids),('event_type','=','rescheduled')])
        elif metric == 'exceptions':
            ids = [r['id'] for r in data['exceptions']]
        elif metric in live_kpis:
            ids = [r['id'] for r in data['exceptions'] if live_kpis[metric](r)]
        else:
            raise ValidationError('Unsupported KPI drill-down.')
        return dict(type='ir.actions.act_window', name='Contributing appointments — refreshed current truth',
                    res_model='gt.dock.booking', view_mode='list,form', views=[(False,'list'),(False,'form')], domain=[('id', 'in', ids)])
