from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain


ROLES = 'gt_warehouse_dock_booking.'


class DockBooking(models.Model):
    _name = 'gt.dock.booking'
    _description = 'Warehouse Dock Appointment'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    _order = 'planned_start desc, id desc'
    _mail_post_access = 'write'

    name = fields.Char(required=True, readonly=True, copy=False, index=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, ondelete='restrict', index=True)
    dock_id = fields.Many2one('gt.dock.door', check_company=True, ondelete='restrict', tracking=True, index=True)
    booking_type = fields.Selection([('scheduled', 'Scheduled'), ('walk_in', 'Walk-in')], required=True, default='scheduled')
    operation_type = fields.Selection([('loading', 'Loading'), ('unloading', 'Unloading')], required=True, default='unloading')
    state = fields.Selection([(s, s.replace('_', ' ').title()) for s in ('draft', 'confirmed', 'arrived', 'in_progress', 'operation_completed', 'departed', 'cancelled', 'no_show')], required=True, default='draft', readonly=True, copy=False, tracking=True, index=True)
    planned_start = fields.Datetime(tracking=True, index=True)
    planned_end = fields.Datetime(tracking=True, index=True)
    planned_duration_minutes = fields.Float(compute='_compute_duration')
    warehouse_timezone = fields.Char(compute='_compute_timezone')
    confirmation_datetime = fields.Datetime(readonly=True, copy=False)
    confirmed_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    responsible_user_id = fields.Many2one('res.users', string='Appointment Scheduler', default=lambda s: s.env.user, check_company=True)
    vehicle_registration = fields.Char(tracking=True)
    trailer_registration = fields.Char()
    vehicle_type = fields.Char()
    driver_name = fields.Char()
    driver_phone = fields.Char()
    carrier_id = fields.Many2one('res.partner', check_company=True)
    transport_reference = fields.Char()
    partner_id = fields.Many2one('res.partner', check_company=True)
    external_reference = fields.Char(index=True)
    picking_link_ids = fields.One2many('gt.dock.booking.picking', 'booking_id', copy=False)
    picking_count = fields.Integer(compute='_compute_counts')
    picking_issue = fields.Boolean(compute='_compute_counts', string='Cancelled linked transfer')
    event_ids = fields.One2many('gt.dock.event', 'booking_id', readonly=True, copy=False)
    event_count = fields.Integer(compute='_compute_counts')
    cancellation_reason = fields.Text(readonly=True, copy=False)
    cancelled_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    cancellation_datetime = fields.Datetime(readonly=True, copy=False)
    reschedule_count = fields.Integer(readonly=True, copy=False, default=0)
    notes = fields.Text()

    _reference_unique = models.Constraint('UNIQUE(company_id, name)', 'Appointment reference must be unique in its company.')
    _interval_positive = models.Constraint('CHECK(planned_end IS NULL OR planned_start IS NULL OR planned_end > planned_start)', 'Appointment end must be after start.')
    _capacity_index = models.Index('(dock_id, state, planned_start, planned_end)')
    _warehouse_future_index = models.Index('(warehouse_id, state, planned_end)')
    _controlled = frozenset({'name', 'state', 'confirmation_datetime', 'confirmed_by_id', 'cancellation_reason', 'cancelled_by_id', 'cancellation_datetime', 'reschedule_count', 'event_ids'})

    def _notify_get_recipients(self, message, **kwargs):
        return []

    def _require_scheduler(self):
        if not self.env.su and not self.env.user.has_group(ROLES + 'group_dock_scheduler'):
            raise AccessError(_('Only authorized scheduling users can change dock appointments.'))

    @api.depends('planned_start', 'planned_end')
    def _compute_duration(self):
        for b in self:
            b.planned_duration_minutes = (b.planned_end - b.planned_start).total_seconds() / 60 if b.planned_start and b.planned_end else 0

    @api.depends('warehouse_id')
    def _compute_timezone(self):
        schedules = self.env['gt.dock.schedule'].search([('warehouse_id', 'in', self.warehouse_id.ids)])
        zones = {s.warehouse_id.id: s.timezone for s in schedules}
        for b in self:
            b.warehouse_timezone = zones.get(b.warehouse_id.id, False)

    def _compute_counts(self):
        event_counts = dict(self.env['gt.dock.event']._read_group([('booking_id', 'in', self.ids)], ['booking_id'], ['__count']))
        links = self.env['gt.dock.booking.picking'].search([('booking_id', 'in', self.ids)])
        Picking = self.env['stock.picking']
        visible = Picking.search([('id', 'in', links.picking_id.ids)]) if Picking.has_access('read') else Picking
        visible_ids = set(visible.ids)
        terminal_ids = set(visible.filtered(lambda p: p.state == 'cancel').ids)
        by_booking = {}
        for link in links:
            by_booking.setdefault(link.booking_id.id, set()).add(link.picking_id.id)
        for b in self:
            ids = by_booking.get(b.id, set())
            b.picking_count = len(ids & visible_ids)
            b.picking_issue = bool(ids & terminal_ids)
            b.event_count = event_counts.get(b, 0)

    def _guard_defaults(self):
        if any('default_' + key in self.env.context for key in self._controlled):
            raise AccessError(_('Workflow defaults cannot be supplied by callers.'))

    @api.model_create_multi
    def create(self, vals_list):
        self._require_scheduler()
        self.check_access('create')
        self._guard_defaults()
        default_vehicle = self.default_get(['vehicle_registration']).get('vehicle_registration')
        values = []
        for original in vals_list:
            v = dict(original)
            if self._controlled & v.keys():
                raise AccessError(_('Appointment references, states and audit values are generated by the workflow.'))
            company = self.env['res.company'].browse(v.get('company_id', self.env.company.id))
            if company not in self.env.companies:
                raise AccessError(_('Select an active authorized company.'))
            reference = self.env['ir.sequence'].sudo().with_company(company).next_by_code('gt.dock.booking')
            if not reference:
                raise ValidationError(_('Configure the dock booking sequence before creating appointments.'))
            v.update(name=reference, state='draft', company_id=company.id)
            v['vehicle_registration'] = ' '.join((v.get('vehicle_registration', default_vehicle) or '').upper().split())
            values.append(v)
        with self.env.cr.savepoint():
            bookings = super().create(values)
            for b in bookings:
                b._event('created', previous_state=False)
            return bookings

    def write(self, vals):
        self._require_scheduler()
        self.check_access('write')
        self._guard_defaults()
        if self._controlled & vals.keys():
            raise AccessError(_('Use the authorized appointment workflow to change state or audit values.'))
        if any(b.state in ('cancelled', 'no_show', 'departed') for b in self):
            raise ValidationError(_('Cancelled appointments are immutable. Create a new appointment.'))
        if any(b.state != 'draft' for b in self) and set(vals) - {'notes'}:
            raise ValidationError(_('Confirmed appointments must be changed using the rescheduling action.'))
        if 'company_id' in vals and any(b.company_id.id != vals['company_id'] for b in self):
            raise ValidationError(_('Create a new appointment to change its reference company.'))
        warehouses = self.warehouse_id | self.env['stock.warehouse'].browse(vals.get('warehouse_id', []))
        with self.env.cr.savepoint():
            self.env['gt.dock.door']._lock_warehouses(warehouses)
            if 'vehicle_registration' in vals:
                vals = dict(vals, vehicle_registration=' '.join((vals['vehicle_registration'] or '').upper().split()))
            result = super().write(vals)
            self._validate_identity()
            self.picking_link_ids._validate_links()
            return result

    def unlink(self):
        raise AccessError(_('Preserve appointment history; cancel appointments instead of deleting them.'))

    def copy(self, default=None):
        self.ensure_one()
        self.check_access('read')
        values = {key: self[key].id if self._fields[key].type == 'many2one' else self[key]
                  for key in ('company_id', 'warehouse_id', 'dock_id', 'booking_type', 'operation_type', 'planned_start', 'planned_end', 'vehicle_registration', 'trailer_registration', 'vehicle_type', 'driver_name', 'driver_phone', 'carrier_id', 'transport_reference', 'partner_id', 'external_reference', 'responsible_user_id', 'notes')}
        values.update(default or {})
        return self.create(values)

    @api.constrains('company_id', 'warehouse_id', 'dock_id', 'operation_type', 'planned_start', 'planned_end')
    def _validate_identity(self):
        for b in self:
            b.warehouse_id.check_access('read')
            if b.company_id not in self.env.companies or b.company_id != b.warehouse_id.company_id:
                raise ValidationError(_('Appointment and warehouse must belong to the active company.'))
            if b.dock_id:
                b.dock_id.check_access('read')
                if b.dock_id.company_id != b.company_id or b.dock_id.warehouse_id != b.warehouse_id:
                    raise ValidationError(_('Select a dock in the appointment warehouse and company.'))
                if not b.dock_id.active or not b.warehouse_id.active or b.dock_id.operation_type not in ('both', b.operation_type):
                    raise ValidationError(_('The selected dock is inactive or does not support this operation.'))
            for value in (b.planned_start, b.planned_end):
                if value and (value.second or value.microsecond):
                    raise ValidationError(_('Appointment times must have exact minute precision.'))
            if b.planned_start and b.planned_end:
                self.env['gt.dock.schedule']._validated_interval(b.planned_start, b.planned_end)

    @api.model
    def _reservation_states(self):
        # Overridden by the operational engine; planned capacity != occupancy.
        return ['confirmed']

    @api.model
    def _conflicts(self, dock, start, end, exclude_ids=()):
        return self.sudo().search_count([('id', 'not in', [i for i in exclude_ids if isinstance(i, int)]), ('dock_id', '=', dock.id), ('state', 'in', self._reservation_states()), ('planned_start', '<', end), ('planned_end', '>', start)], limit=1)

    def _validate_slot(self, dock, start, end):
        self.ensure_one()
        dock.check_access('read')
        if not dock or dock.company_id != self.company_id or dock.warehouse_id != self.warehouse_id or not dock.active or not self.warehouse_id.active or dock.operation_type not in ('both', self.operation_type):
            raise ValidationError(_('Select an active compatible dock in this warehouse and company.'))
        start, end = self.env['gt.dock.schedule']._validated_interval(start, end)
        if any(v.second or v.microsecond for v in (start, end)):
            raise ValidationError(_('Appointment times must have exact minute precision.'))
        schedule = self.env['gt.dock.schedule'].sudo().search([('warehouse_id', '=', self.warehouse_id.id), ('company_id', '=', self.company_id.id)], limit=1)
        if not schedule or not schedule.covers_interval(start, end):
            raise ValidationError(_('This appointment falls outside the warehouse configured working hours.'))
        if self.env['gt.dock.block'].sudo().is_dock_blocked(dock.sudo(), start, end):
            raise ValidationError(_('The selected dock is unavailable because of a maintenance block.'))
        if self._conflicts(dock, start, end, self.ids):
            raise ValidationError(_('The dock is unavailable during the requested appointment interval. Select another dock or time.'))

    @api.model
    def find_available_docks(self, warehouse_id, operation_type, planned_start, planned_end, booking_id=False):
        self.check_access('read')
        warehouse = self.env['stock.warehouse'].browse(warehouse_id)
        warehouse.check_access('read')
        if warehouse.company_id not in self.env.companies:
            raise AccessError(_('Select an active authorized company.'))
        if operation_type not in ('loading', 'unloading'):
            raise ValidationError(_('Select loading or unloading.'))
        exclude = self.browse(booking_id) if booking_id else self.browse()
        exclude.check_access('read')
        if exclude and (exclude.warehouse_id != warehouse or exclude.state != 'confirmed'):
            raise ValidationError(_('Only the current confirmed appointment can be excluded.'))
        if exclude and exclude.operation_type != operation_type:
            raise ValidationError(_('The operation must match the current appointment.'))
        start, end = self.env['gt.dock.schedule']._validated_interval(planned_start, planned_end)
        if any(v.second or v.microsecond for v in (start, end)):
            raise ValidationError(_('Appointment times must have exact minute precision.'))
        schedule = self.env['gt.dock.schedule'].sudo().search([('warehouse_id', '=', warehouse.id), ('company_id', '=', warehouse.company_id.id)], limit=1)
        if not warehouse.active or not schedule or not schedule.covers_interval(start, end):
            return []
        docks = self.env['gt.dock.door'].search([('warehouse_id', '=', warehouse.id), ('company_id', '=', warehouse.company_id.id), ('operation_type', 'in', ['both', operation_type])])
        blocked = self.env['gt.dock.block'].sudo()._read_group([
            ('dock_id', 'in', docks.ids), ('active', '=', True), ('start_datetime', '<', end), ('end_datetime', '>', start)], ['dock_id'], [])
        reserved = self.sudo()._read_group([
            ('dock_id', 'in', docks.ids), ('id', 'not in', exclude.ids), ('state', 'in', self._reservation_states()),
            ('planned_start', '<', end), ('planned_end', '>', start)], ['dock_id'], [])
        unavailable = {dock.id for (dock,) in blocked + reserved}
        return [dock.id for dock in docks if dock.id not in unavailable]

    def _lock(self):
        self._require_scheduler()
        self.check_access('write')
        self.env['gt.dock.door']._lock_warehouses(self.warehouse_id)
        self.invalidate_recordset()

    def _event(self, kind, previous_state=None, old=None, reason=False, details=None):
        self.ensure_one()
        old = old or (self.dock_id, self.planned_start, self.planned_end)
        vals = dict(booking_id=self.id, company_id=self.company_id.id, event_type=kind,
                    event_datetime=fields.Datetime.now(), performed_by_id=self.env.uid,
                    previous_state=previous_state, new_state=self.state,
                    previous_dock_id=old[0].id, previous_planned_start=old[1], previous_planned_end=old[2],
                    new_dock_id=self.dock_id.id, new_planned_start=self.planned_start, new_planned_end=self.planned_end,
                    reason=reason, booking_reference=self.name, previous_dock_label=old[0].display_name,
                    new_dock_label=self.dock_id.display_name, warehouse_label=self.warehouse_id.display_name,
                    warehouse_timezone=self.env['gt.dock.schedule'].sudo().search([('warehouse_id', '=', self.warehouse_id.id)], limit=1).timezone)
        vals.update(operational_snapshot=self._operational_snapshot(), details=details or {})
        return self.env['gt.dock.event']._record_event(vals)

    def action_confirm(self):
        with self.env.cr.savepoint():
            self._lock()
            for b in self:
                if b.state == 'confirmed':
                    continue
                if b.state != 'draft':
                    raise ValidationError(_('Cancelled appointments cannot be confirmed.'))
                if not (b.vehicle_registration or '').strip():
                    raise ValidationError(_('Vehicle registration is required before confirmation.'))
                b._validate_identity()
                b._validate_slot(b.dock_id, b.planned_start, b.planned_end)
                b.picking_link_ids._validate_links(reserving=True)
                super(DockBooking, b).write(dict(state='confirmed', confirmation_datetime=fields.Datetime.now(), confirmed_by_id=self.env.uid))
                b._event('confirmed', previous_state='draft')
        return True

    def _reschedule(self, dock, start, end, reason, snapshot):
        self.ensure_one()
        with self.env.cr.savepoint():
            self._lock()
            old = (self.dock_id, self.planned_start, self.planned_end)
            if self.state != 'confirmed':
                raise ValidationError(_('Only confirmed appointments can be rescheduled.'))
            if snapshot != (old[0].id, old[1], old[2], self.reschedule_count):
                raise ValidationError(_('This appointment has changed since the rescheduling window was opened. Review its current details.'))
            if not (reason or '').strip():
                raise ValidationError(_('A rescheduling reason is required.'))
            start, end = self.env['gt.dock.schedule']._validated_interval(start, end)
            if (dock, start, end) == old:
                raise ValidationError(_('Change the dock or planned interval before rescheduling.'))
            self._validate_slot(dock, start, end)
            self.picking_link_ids._validate_links(reserving=True, check_state=False)
            super(DockBooking, self).write(dict(dock_id=dock.id, planned_start=start, planned_end=end, reschedule_count=self.reschedule_count + 1))
            self._event('rescheduled', previous_state='confirmed', old=old, reason=reason.strip())
        return True

    def action_cancel(self, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError(_('A cancellation reason is required.'))
        with self.env.cr.savepoint():
            self._lock()
            for b in self:
                if b.state == 'cancelled':
                    continue
                if b.state not in ('draft', 'confirmed'):
                    raise ValidationError(_('This appointment cannot be cancelled in its current state.'))
                old_state = b.state
                super(DockBooking, b).write(dict(state='cancelled', cancellation_reason=reason.strip(), cancelled_by_id=self.env.uid, cancellation_datetime=fields.Datetime.now()))
                b._event('cancelled', previous_state=old_state, reason=reason.strip())
        return True

    def action_reschedule_wizard(self):
        self.ensure_one()
        self._require_scheduler()
        self.check_access('write')
        wizard = self.env['gt.dock.reschedule.wizard'].create({'booking_id': self.id})
        return dict(type='ir.actions.act_window', name=_('Reschedule Appointment'), res_model=wizard._name, res_id=wizard.id, view_mode='form', target='new')

    def action_cancel_wizard(self):
        self.ensure_one()
        self._require_scheduler()
        self.check_access('write')
        return dict(type='ir.actions.act_window', name=_('Cancel Appointment'), res_model='gt.dock.cancel.wizard', view_mode='form', target='new', context={'default_booking_id': self.id})

    def action_view_pickings(self):
        self.ensure_one()
        self.check_access('read')
        self.env['stock.picking'].check_access('read')
        pickings = self.env['stock.picking'].search([('id', 'in', self.picking_link_ids.picking_id.ids)])
        return dict(type='ir.actions.act_window', name=_('Transfers'), res_model='stock.picking', view_mode='list,form', domain=[('id', 'in', pickings.ids)])

    def action_available_docks(self):
        self.ensure_one()
        self.check_access('read')
        ids = self.find_available_docks(self.warehouse_id.id, self.operation_type, self.planned_start, self.planned_end,
                                        booking_id=self.id if self.state == 'confirmed' else False)
        return dict(type='ir.actions.act_window', name=_('Available docks — advisory; revalidated at confirmation'),
                    res_model='gt.dock.door', view_mode='list,form', domain=[('id', 'in', ids)])

    @api.model
    def _validate_future_configuration(self, warehouses):
        bookings = self.sudo().search([('warehouse_id', 'in', warehouses.ids), ('state', 'in', self._reservation_states()), ('planned_end', '>', fields.Datetime.now())])
        for b in bookings:
            b._validate_slot(b.dock_id, b.planned_start, b.planned_end)


class DockEvent(models.Model):
    _name = 'gt.dock.event'
    _description = 'Immutable Dock Appointment Event'
    _order = 'event_datetime desc, id desc'
    _check_company_auto = True

    booking_id = fields.Many2one('gt.dock.booking', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one('res.company', required=True, index=True)
    event_type = fields.Selection([(s, s.title()) for s in ('created', 'confirmed', 'rescheduled', 'cancelled', 'arrived', 'operation_started', 'operation_completed', 'departed', 'no_show', 'corrected', 'exception_acknowledged', 'operational_start_authorized')], required=True)
    event_datetime = fields.Datetime(required=True)
    performed_by_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    previous_state = fields.Char()
    new_state = fields.Char(required=True)
    previous_dock_id = fields.Many2one('gt.dock.door', check_company=True, ondelete='restrict')
    new_dock_id = fields.Many2one('gt.dock.door', check_company=True, ondelete='restrict')
    previous_planned_start = fields.Datetime()
    previous_planned_end = fields.Datetime()
    new_planned_start = fields.Datetime()
    new_planned_end = fields.Datetime()
    reason = fields.Text()
    booking_reference = fields.Char(required=True)
    previous_dock_label = fields.Char()
    new_dock_label = fields.Char()
    warehouse_label = fields.Char()
    warehouse_timezone = fields.Char()

    _booking_time_index = models.Index('(booking_id, event_datetime, id)')

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if self.env.su or domain.is_false():
            return domain
        return domain & Domain('booking_id', 'any!', self.env['gt.dock.booking']._search([]))

    @api.model
    def _record_event(self, values):
        # Private RPC-inaccessible entry. No caller-controlled context capability.
        return super(DockEvent, self.sudo()).create(values)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Appointment events are created only by business actions.'))

    def write(self, vals):
        raise AccessError(_('Appointment events are immutable.'))

    def unlink(self):
        raise AccessError(_('Appointment event history cannot be deleted.'))
