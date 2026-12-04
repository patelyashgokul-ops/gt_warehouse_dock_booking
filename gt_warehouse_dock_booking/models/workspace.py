from datetime import timedelta

from markupsafe import Markup
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .booking import ROLES


class WorkspaceBooking(models.Model):
    _inherit = 'gt.dock.booking'

    calendar_title = fields.Char(compute='_compute_workspace_labels')
    display_timezone = fields.Char(compute='_compute_workspace_labels')
    warehouse_local_interval = fields.Char(compute='_compute_workspace_labels')

    @api.depends('name', 'dock_id.code', 'vehicle_registration', 'operation_type', 'planned_start', 'planned_end', 'warehouse_timezone')
    @api.depends_context('tz', 'uid')
    def _compute_workspace_labels(self):
        import pytz
        for b in self:
            b.calendar_title = '%s | %s | %s | %s' % (b.dock_id.code or '—', b.vehicle_registration or '—',
                dict(b._fields['operation_type']._description_selection(self.env)).get(b.operation_type, ''), b.name)
            b.display_timezone = self.env.context.get('tz') or self.env.user.tz or 'UTC'
            tz = pytz.timezone(b.warehouse_timezone or 'UTC')
            def local(value):
                return pytz.UTC.localize(value).astimezone(tz).strftime('%Y-%m-%d %H:%M %Z') if value else '—'
            b.warehouse_local_interval = '%s → %s' % (local(b.planned_start), local(b.planned_end))


class DockWorkspace(models.TransientModel):
    _name = 'gt.dock.workspace'
    _description = 'Dock Scheduling Workspace'

    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    warehouse_id = fields.Many2one('stock.warehouse', required=True,
        default=lambda self: self.env['stock.warehouse'].search([('company_id', '=', self.env.company.id)], limit=1))
    dock_id = fields.Many2one('gt.dock.door')
    start_datetime = fields.Datetime(required=True, default=lambda self: fields.Datetime.now().replace(second=0, microsecond=0))
    end_datetime = fields.Datetime(required=True, default=lambda self: fields.Datetime.now().replace(second=0, microsecond=0) + timedelta(days=1))
    operation_type = fields.Selection([('loading', 'Loading'), ('unloading', 'Unloading')])
    booking_type = fields.Selection([('scheduled', 'Scheduled'), ('walk_in', 'Walk-in')])
    state = fields.Selection([(s, s.replace('_', ' ').title()) for s in
        ('draft', 'confirmed', 'arrived', 'in_progress', 'operation_completed', 'departed', 'cancelled', 'no_show')])
    responsible_user_id = fields.Many2one('res.users')
    carrier_id = fields.Many2one('res.partner')
    vehicle_registration = fields.Char()
    exceptions_only = fields.Boolean()
    page = fields.Integer(default=0, help='Zero-based page; up to 100 records per section.')
    last_refresh = fields.Datetime(readonly=True)
    snapshot = fields.Html(readonly=True, sanitize=True)

    @api.depends('warehouse_id')
    def _compute_display_name(self):
        for workspace in self:
            workspace.display_name = self.env._('Dock Workspace — %s', workspace.warehouse_id.display_name or '')

    def _scope(self):
        self.ensure_one()
        self.check_access('read')
        self.env['gt.dock.booking'].check_access('read')
        if not self.env.su and not any(self.env.user.has_group(ROLES + 'group_dock_' + r)
                                     for r in ('scheduler', 'gate_operator', 'operator', 'manager')):
            raise AccessError(self.env._('You are not authorized to access the dock workspace.'))
        if self.company_id not in self.env.companies:
            raise AccessError(self.env._('Select an active authorized company.'))
        self.warehouse_id.check_access('read')
        if not self.warehouse_id or self.warehouse_id.company_id != self.company_id:
            raise ValidationError(self.env._('Select a warehouse in the selected company.'))
        if self.dock_id:
            self.dock_id.check_access('read')
            if self.dock_id.warehouse_id != self.warehouse_id:
                raise ValidationError(self.env._('The dock must belong to the selected warehouse.'))
        if not self.start_datetime or not self.end_datetime or not timedelta(0) < self.end_datetime - self.start_datetime <= timedelta(days=31):
            raise ValidationError(self.env._('Select a positive interval of at most 31 days. Dates use your display timezone.'))
        if not 0 <= self.page <= 10000:
            raise ValidationError(self.env._('The page must be between 0 and 10000.'))
        for record in (self.responsible_user_id, self.carrier_id):
            if record: record.check_access('read')
        domain = [('company_id', '=', self.company_id.id), ('warehouse_id', '=', self.warehouse_id.id)]
        for name in ('dock_id', 'operation_type', 'booking_type', 'responsible_user_id', 'carrier_id', 'state'):
            if self[name]:
                domain.append((name, '=', self[name].id if self._fields[name].type == 'many2one' else self[name]))
        if self.vehicle_registration:
            domain.append(('vehicle_registration', 'ilike', self.vehicle_registration[:100]))
        if self.exceptions_only: domain.append(('has_operational_exception', '=', True))
        return domain

    def action_refresh(self):
        domain = self._scope()
        cutoff = fields.Datetime.now()
        Booking = self.env['gt.dock.booking']
        docks = self.env['gt.dock.door'].with_context(active_test=False).search([
            ('warehouse_id', '=', self.warehouse_id.id)] + ([('id', '=', self.dock_id.id)] if self.dock_id else []),
            offset=self.page * 100, limit=101)
        planned = Booking.search(domain + [('planned_start', '<', self.end_datetime), ('planned_end', '>', self.start_datetime)],
                                 order='planned_start,id', offset=self.page * 100, limit=101)
        waiting = Booking.search(domain + [('state', '=', 'arrived')], order='actual_arrival,id', offset=self.page * 100, limit=101)
        exceptions = Booking.search(domain + [('state', 'in', ['confirmed', 'arrived', 'in_progress', 'operation_completed']),
            ('has_operational_exception', '=', True)], order='planned_start,id', offset=self.page * 100, limit=101)
        occupants = Booking.search([('warehouse_id', '=', self.warehouse_id.id), ('dock_id', 'in', docks.ids), ('state', '=', 'in_progress')])
        blocks = self.env['gt.dock.block'].search([('dock_id', 'in', docks.ids),
            ('start_datetime', '<', self.end_datetime), ('end_datetime', '>', self.start_datetime)], limit=1000)
        current_blocks = self.env['gt.dock.block'].search([('dock_id', 'in', docks.ids),
            ('start_datetime', '<=', cutoff), ('end_datetime', '>', cutoff)])
        schedule = self.env['gt.dock.schedule'].search([('warehouse_id', '=', self.warehouse_id.id)], limit=1)
        working = bool(schedule and schedule.covers_interval(cutoff, cutoff + timedelta(microseconds=1)))
        # Planned availability is interval validation through the existing service, not occupancy.
        available = {operation: set(Booking.find_available_docks(self.warehouse_id.id, operation, self.start_datetime, self.end_datetime))
                     for operation in ([self.operation_type] if self.operation_type else ['loading', 'unloading'])} if schedule else {}
        metrics = (planned | waiting | exceptions | occupants)._operational_metrics_at(cutoff)
        by_dock = {b.dock_id.id: b for b in occupants}
        def table(title, headings, rows, more=False):
            return Markup('<section class="mb-4"><h3>%s</h3><div class="table-responsive"><table class="table table-sm"><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div><p>%s</p></section>') % (
                title, Markup('').join(Markup('<th>%s</th>') % h for h in headings),
                Markup('').join(Markup('<tr>%s</tr>') % Markup('').join(Markup('<td>%s</td>') % (v if v is not None else '—') for v in row) for row in rows),
                self.env._('More records exist: increase the page.') if more else (self.env._('No records found.') if not rows else ''))
        rows = []
        for dock in docks[:100]:
            b = by_dock.get(dock.id)
            conditions = []
            if not dock.active: conditions.append(self.env._('Inactive'))
            if not working: conditions.append(self.env._('Outside working hours'))
            effective = current_blocks.filtered(lambda block: block.dock_id == dock)
            if effective: conditions.append(self.env._('Maintenance blocked'))
            if b or dock.is_occupied:
                conditions.append(self.env._('Occupied'))
                if b and metrics[b.id]['is_dock_overrun']: conditions.append(self.env._('Overrun: %s min', round(metrics[b.id]['live_overrun_minutes'], 1)))
            if not conditions: conditions.append(self.env._('Available physically now'))
            rows.append([dock.code, dock.operation_type, ', '.join(conditions), b.name if b else '—',
                         ', '.join(op for op, ids in available.items() if dock.id in ids) or self.env._('Not reservable in selected interval'),
                         '; '.join('%s → %s UTC' % (x.start_datetime, x.end_datetime) for x in blocks.filtered(lambda x: x.dock_id == dock))])
        content = table(self.env._('Dock conditions now / reservation for selected interval'),
            [self.env._('Dock'), self.env._('Operations'), self.env._('Current conditions'), self.env._('Occupant'), self.env._('Planned compatibility'), self.env._('Maintenance in range')], rows, len(docks) > 100)
        if len(blocks) == 1000:
            content += Markup('<p>%s</p>') % self.env._('Maintenance display is limited to 1000 intervals. Narrow the range to review more; current conditions and reservation validation remain authoritative.')
        def booking_rows(records):
            states = dict(Booking._fields['state']._description_selection(self.env))
            def duration(value):
                return round(value, 1) if value is not None else None
            return [[b.name, b.vehicle_registration, b.dock_id.code, states[b.state], b.warehouse_local_interval,
                     duration(metrics[b.id]['live_waiting_minutes']), duration(metrics[b.id]['live_overrun_minutes']), metrics[b.id]['operational_exceptions']] for b in records[:100]]
        headings = [self.env._('Booking'), self.env._('Vehicle'), self.env._('Dock'), self.env._('Status'), self.env._('Warehouse-local interval'), self.env._('Waiting min'), self.env._('Overrun min'), self.env._('Exceptions')]
        for title, records in [(self.env._('Planned appointments'), planned), (self.env._('Waiting vehicles — longest first; current, independent of date range'), waiting),
                               (self.env._('Current operational exceptions'), exceptions)]:
            content += table(title, headings, booking_rows(records), len(records) > 100)
        self.write({'last_refresh': cutoff, 'snapshot': content})
        return dict(type='ir.actions.act_window', name=self.env._('Dock Workspace'), res_model=self._name,
                    res_id=self.id, view_mode='form', target='current')
