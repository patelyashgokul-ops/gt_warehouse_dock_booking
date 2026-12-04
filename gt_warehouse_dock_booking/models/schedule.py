import math
from datetime import datetime, time, timedelta

import pytz
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


class DockSchedule(models.Model):
    _name = 'gt.dock.schedule'
    _description = 'Warehouse Dock Working Schedule'
    _inherit = ['gt.dock.configuration.mixin', 'mail.thread']
    _check_company_auto = True
    _rec_name = 'warehouse_id'
    _mail_post_access = 'write'

    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company, tracking=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, ondelete='restrict', tracking=True)
    timezone = fields.Selection([(tz, tz) for tz in pytz.all_timezones], required=True, default='UTC', tracking=True)
    active = fields.Boolean(default=True, tracking=True)
    late_arrival_grace_minutes = fields.Integer(default=15, required=True, tracking=True)
    no_show_grace_minutes = fields.Integer(default=30, required=True, tracking=True)
    waiting_alert_minutes = fields.Integer(default=30, required=True, tracking=True)
    line_ids = fields.One2many('gt.dock.schedule.line', 'schedule_id', string='Working periods')

    _warehouse_uniq = models.Constraint('UNIQUE(warehouse_id)', 'Only one dock schedule is allowed per warehouse, including archived schedules.')
    _thresholds_valid = models.Constraint('CHECK(late_arrival_grace_minutes >= 0 AND no_show_grace_minutes >= 0 AND waiting_alert_minutes > 0)', 'Grace periods must be non-negative and the waiting alert must be positive.')

    @api.constrains('company_id', 'warehouse_id', 'timezone', 'line_ids')
    def _validate_schedule(self):
        for schedule in self:
            if schedule.company_id != schedule.warehouse_id.company_id:
                raise ValidationError(_('Schedule and warehouse companies must match.'))
            if schedule.timezone not in pytz.all_timezones_set:
                raise ValidationError(_('Choose a valid IANA timezone.'))
            schedule.line_ids._validate_periods()

    def warehouse_local_datetime(self, value):
        self.ensure_one()
        self.check_access('read')
        value = fields.Datetime.to_datetime(value)
        if value.tzinfo:
            raise ValidationError(_('Supply a naive UTC datetime.'))
        return pytz.UTC.localize(value).astimezone(pytz.timezone(self.timezone))

    def working_periods(self, local_date):
        self.ensure_one()
        self.check_access('read')
        if not self.active:
            return []
        return [(line.opening_time, line.closing_time) for line in self.line_ids.filtered(
            lambda line: line.active and int(line.weekday) == local_date.weekday()).sorted('opening_time')]

    def _utc_intervals(self, start, end):
        """Fail closed on DST transition periods with ambiguous/nonexistent endpoints.

        Valid endpoints span the actual UTC elapsed time (23/25 hour full days).
        """
        self.ensure_one()
        self.check_access('read')
        start, end = self._validated_interval(start, end)
        tz = pytz.timezone(self.timezone)
        day = self.warehouse_local_datetime(start).date()
        last = self.warehouse_local_datetime(end).date()
        intervals = []
        while day <= last:
            for opening, closing in self.working_periods(day):
                midnight = datetime.combine(day, time())
                try:
                    left = tz.localize(midnight + timedelta(minutes=round(opening * 60)), is_dst=None)
                    right = tz.localize(midnight + timedelta(minutes=round(closing * 60)), is_dst=None)
                except (pytz.AmbiguousTimeError, pytz.NonExistentTimeError):
                    continue
                left = max(start, left.astimezone(pytz.UTC).replace(tzinfo=None))
                right = min(end, right.astimezone(pytz.UTC).replace(tzinfo=None))
                if left < right:
                    intervals.append((left, right))
            day += timedelta(days=1)
        merged = []
        for left, right in sorted(intervals):
            if merged and left <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
            else:
                merged.append((left, right))
        return merged

    @api.model
    def _validated_interval(self, start, end):
        start, end = fields.Datetime.to_datetime(start), fields.Datetime.to_datetime(end)
        if not start or not end or start.tzinfo or end.tzinfo or end <= start:
            raise ValidationError(_('Supply a positive interval using naive UTC datetimes.'))
        return start, end

    def covers_interval(self, start, end):
        start, end = self._validated_interval(start, end)
        return self._utc_intervals(start, end) == [(start, end)]

    def available_working_minutes(self, start, end):
        """Scheduled working minutes before dock-specific maintenance subtraction."""
        return sum((right - left).total_seconds() / 60 for left, right in self._utc_intervals(start, end))


class DockScheduleLine(models.Model):
    _name = 'gt.dock.schedule.line'
    _description = 'Warehouse Dock Working Period'
    _inherit = ['gt.dock.configuration.mixin']
    _check_company_auto = True
    _order = 'weekday, opening_time, sequence, id'

    schedule_id = fields.Many2one('gt.dock.schedule', required=True, ondelete='restrict', check_company=True)
    company_id = fields.Many2one(related='schedule_id.company_id', store=True)
    warehouse_id = fields.Many2one(related='schedule_id.warehouse_id', store=True)
    active = fields.Boolean(default=True)
    weekday = fields.Selection([(str(i), name) for i, name in enumerate(
        ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'])], required=True)
    opening_time = fields.Float(required=True)
    closing_time = fields.Float(required=True)
    sequence = fields.Integer(default=10)

    _range_valid = models.Constraint('CHECK(opening_time >= 0 AND opening_time < closing_time AND closing_time <= 24)', 'Hours must satisfy 0 ≤ opening < closing ≤ 24. Split overnight periods at midnight.')

    @api.model_create_multi
    def create(self, vals_list):
        self._require_manager()
        default_schedule = self.default_get(['schedule_id']).get('schedule_id')
        vals_list = [dict(v, schedule_id=v.get('schedule_id', default_schedule)) for v in vals_list]
        schedules = self.env['gt.dock.schedule'].browse(sorted({v['schedule_id'] for v in vals_list if v.get('schedule_id')}))
        schedules.check_access('write')
        self._lock_warehouses(schedules.warehouse_id)
        if any({'company_id', 'warehouse_id'} & v.keys() for v in vals_list):
            raise ValidationError(_('Working period company and warehouse are inherited from the schedule.'))
        result = super().create(vals_list)
        for line in result:
            line.schedule_id.message_post(body=_('Working period added: %s', line._period_description()))
        return result

    def _period_description(self):
        self.ensure_one()
        weekday = dict(self._fields['weekday']._description_selection(self.env))[self.weekday]
        opening_hour, opening_minute = divmod(round(self.opening_time * 60), 60)
        closing_hour, closing_minute = divmod(round(self.closing_time * 60), 60)
        return _('%(weekday)s %(opening)s–%(closing)s (%(status)s)',
                 weekday=weekday, opening=f'{opening_hour:02}:{opening_minute:02}',
                 closing=f'{closing_hour:02}:{closing_minute:02}', status=_('Active') if self.active else _('Archived'))

    def write(self, vals):
        if {'schedule_id', 'company_id', 'warehouse_id'} & vals.keys():
            raise ValidationError(_('Working periods cannot be reassigned. Archive and add a new period.'))
        previous = {line.id: line._period_description() for line in self}
        result = super().write(vals)
        for line in self:
            line.schedule_id.message_post(body=_('Working period changed: %(old)s → %(new)s',
                old=previous[line.id], new=line._period_description()))
        return result

    @api.constrains('schedule_id', 'weekday', 'opening_time', 'closing_time', 'active')
    def _validate_periods(self):
        for line in self:
            for value in (line.opening_time, line.closing_time):
                if not math.isfinite(value) or not math.isclose(value * 60, round(value * 60), abs_tol=1e-7, rel_tol=0):
                    raise ValidationError(_('Working hours must have exact minute precision.'))
            if not 0 <= line.opening_time < line.closing_time <= 24:
                raise ValidationError(_('Use positive same-day periods between 00:00 and 24:00; split overnight hours.'))
            if line.active and self.with_context(active_test=False).search_count([
                    ('id', '!=', line.id), ('schedule_id', '=', line.schedule_id.id),
                    ('weekday', '=', line.weekday), ('active', '=', True),
                    ('opening_time', '<', line.closing_time), ('closing_time', '>', line.opening_time)]):
                raise ValidationError(_('Working periods on the same weekday cannot overlap. Adjacent periods are allowed.'))
