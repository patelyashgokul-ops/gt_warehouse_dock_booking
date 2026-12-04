from datetime import timedelta
import json

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain
from odoo.tools import SQL

from .booking import DockBooking, ROLES

TIMES = ('actual_arrival', 'actual_operation_start', 'actual_operation_end', 'actual_departure')
IDENTITY = ('vehicle_registration', 'driver_name', 'driver_phone', 'carrier_id')
POLICY = ('effective_late_grace', 'effective_no_show_grace', 'effective_waiting_threshold', 'policy_timezone')
CONTROLLED = frozenset(TIMES + POLICY + ('arrival_registered_by_id', 'operation_started_by_id',
    'operation_completed_by_id', 'departure_registered_by_id', 'no_show_datetime', 'no_show_by_id',
    'no_show_reason', 'correction_count', 'policy_captured', 'picking_acknowledgments',
    'start_exception_reason', 'start_exception_codes'))


class DockOperations(models.Model):
    _inherit = 'gt.dock.booking'

    actual_arrival = fields.Datetime(readonly=True, copy=False, index=True)
    actual_operation_start = fields.Datetime(readonly=True, copy=False, index=True)
    actual_operation_end = fields.Datetime(readonly=True, copy=False, index=True)
    actual_departure = fields.Datetime(readonly=True, copy=False)
    arrival_registered_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    operation_started_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    operation_completed_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    departure_registered_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    no_show_datetime = fields.Datetime(readonly=True, copy=False)
    no_show_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    no_show_reason = fields.Text(readonly=True, copy=False)
    correction_count = fields.Integer(readonly=True, copy=False)
    policy_captured = fields.Boolean(readonly=True, copy=False)
    effective_late_grace = fields.Integer(readonly=True, copy=False)
    effective_no_show_grace = fields.Integer(readonly=True, copy=False)
    effective_waiting_threshold = fields.Integer(readonly=True, copy=False)
    policy_timezone = fields.Char(readonly=True, copy=False)
    picking_acknowledgments = fields.Json(readonly=True, copy=False)
    start_exception_reason = fields.Text(readonly=True, copy=False)
    start_exception_codes = fields.Json(readonly=True, copy=False)

    waiting_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    operation_duration_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    turnaround_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    arrival_delay_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    start_delay_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    overrun_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    live_waiting_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    live_operation_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    live_premises_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    live_overrun_minutes = fields.Float(compute='_compute_operational_metrics', digits=(16, 2))
    is_late_arrival = fields.Boolean(compute='_compute_operational_metrics', search='_search_late')
    is_excessive_waiting = fields.Boolean(compute='_compute_operational_metrics', search='_search_waiting')
    waiting_threshold_breached = fields.Boolean(compute='_compute_operational_metrics')
    is_dock_overrun = fields.Boolean(compute='_compute_operational_metrics', search='_search_overrun')
    is_no_show_candidate = fields.Boolean(compute='_compute_operational_metrics', search='_search_no_show')
    is_overdue_not_started = fields.Boolean(compute='_compute_operational_metrics', search='_search_overdue')
    has_operational_exception = fields.Boolean(compute='_compute_operational_metrics', search='_search_exception')
    operational_exceptions = fields.Text(compute='_compute_operational_metrics')
    dock_occupied = fields.Boolean(compute='_compute_operational_metrics')
    occupying_booking_id = fields.Many2one('gt.dock.booking', compute='_compute_operational_metrics')

    _controlled = DockBooking._controlled | CONTROLLED
    _one_occupant = models.UniqueIndex("(dock_id) WHERE state = 'in_progress'", 'This physical dock is already occupied.')
    _actual_history = models.Index('(dock_id, actual_operation_start, actual_operation_end) WHERE actual_operation_start IS NOT NULL')
    _waiting_queue = models.Index("(warehouse_id, actual_arrival) WHERE state = 'arrived'")
    _timestamp_order = models.Constraint('''CHECK(
        (actual_operation_start IS NULL OR actual_operation_start >= actual_arrival) AND
        (actual_operation_end IS NULL OR actual_operation_end >= actual_operation_start) AND
        (actual_departure IS NULL OR actual_departure >= actual_operation_end))''', 'Actual timestamps must follow the vehicle lifecycle.')
    _timestamp_presence = models.Constraint('''CHECK(
        (actual_arrival IS NOT NULL) = (state IN ('arrived','in_progress','operation_completed','departed')) AND
        (actual_operation_start IS NOT NULL) = (state IN ('in_progress','operation_completed','departed')) AND
        (actual_operation_end IS NOT NULL) = (state IN ('operation_completed','departed')) AND
        (actual_departure IS NOT NULL) = (state = 'departed') AND
        (state != 'in_progress' OR dock_id IS NOT NULL))''', 'Actual timestamps must match the current lifecycle stage.')

    @api.model
    def _reservation_states(self):
        return ['confirmed', 'arrived', 'in_progress', 'operation_completed', 'departed']

    @api.model
    def _picking_exclusivity_states(self):
        return ['confirmed', 'arrived', 'in_progress', 'operation_completed']

    def _require_operational_role(self, role):
        if not self.env.su and not self.env.user.has_group(ROLES + 'group_dock_' + role):
            raise AccessError(_('You are not authorized for this vehicle operation.'))

    def _operational_lock(self, role):
        self._require_operational_role(role)
        self.check_access('write')
        self.env['gt.dock.door']._lock_warehouses(self.warehouse_id)
        self.invalidate_recordset()
        self.dock_id.invalidate_recordset()
        self.warehouse_id.invalidate_recordset()
        if any(b.company_id not in self.env.companies for b in self):
            raise AccessError(_('Select an active authorized company.'))

    def _operational_write(self, values):
        # Private, RPC-inaccessible; callers have checked role/access and resources.
        result = super(DockBooking, self).write(values)
        if 'state' in values:
            self.dock_id.invalidate_recordset(['current_booking_id', 'is_occupied'])
            self.invalidate_model(['dock_occupied', 'occupying_booking_id'])
        return result

    def _policy_values(self):
        self.ensure_one()
        schedule = self.env['gt.dock.schedule'].with_context(active_test=False).search([
            ('warehouse_id', '=', self.warehouse_id.id)], limit=1)
        if not schedule:
            raise ValidationError(_('Configure the warehouse operational policies.'))
        return dict(policy_captured=True, effective_late_grace=schedule.late_arrival_grace_minutes,
            effective_no_show_grace=schedule.no_show_grace_minutes,
            effective_waiting_threshold=schedule.waiting_alert_minutes, policy_timezone=schedule.timezone)

    def action_confirm(self):
        with self.env.cr.savepoint():
            self._lock()
            for b in self.filtered(lambda b: b.state == 'draft'):
                b._operational_write(b._policy_values())
            return super().action_confirm()

    def _effective_policy(self):
        self.ensure_one()
        # Legacy confirmations acquire a snapshot at their first physical action.
        return {k: self[k] for k in POLICY} if self.policy_captured else self._policy_values()

    def _capture_policy(self):
        if not self.policy_captured:
            self._operational_write(self._policy_values())

    def _operational_snapshot(self):
        self.ensure_one()
        values = {k: fields.Datetime.to_string(self[k]) if self[k] else False for k in TIMES}
        values.update({k: self[k] for k in POLICY})
        values.update(policy_captured=self.policy_captured, correction_count=self.correction_count,
            vehicle_registration=self.vehicle_registration, driver_name=self.driver_name,
            carrier_label=self.carrier_id.display_name, start_exception_codes=self.start_exception_codes or [])
        return values

    def _correction_snapshot(self):
        self.ensure_one()
        values = self._operational_snapshot()
        # Phone protects against stale edits but never enters event payloads.
        values.update(state=self.state, driver_phone=self.driver_phone, carrier_id=self.carrier_id.id)
        return json.dumps(values, sort_keys=True)

    @api.constrains(*TIMES, 'state')
    def _validate_actual_times(self):
        now = fields.Datetime.now()
        required = {'draft': 0, 'confirmed': 0, 'cancelled': 0, 'no_show': 0,
            'arrived': 1, 'in_progress': 2, 'operation_completed': 3, 'departed': 4}
        for b in self:
            values = [b[k] for k in TIMES]
            count = required[b.state]
            if any(not v for v in values[:count]) or any(values[count:]):
                raise ValidationError(_('Actual timestamps must match the current lifecycle stage.'))
            present = values[:count]
            if any(v > now for v in present) or present != sorted(present):
                raise ValidationError(_('Actual timestamps must be chronological UTC values and cannot be in the future.'))

    def _validate_actual_overlap(self):
        for b in self:
            start, end = b.actual_operation_start, b.actual_operation_end
            if not start or end == start:
                continue  # Empty half-open historical intervals occupy nothing.
            self.flush_model(['actual_operation_start', 'actual_operation_end', 'dock_id'])
            self.env.cr.execute('''SELECT 1 FROM gt_dock_booking WHERE dock_id=%s AND id!=%s
                AND actual_operation_start IS NOT NULL
                AND (actual_operation_end IS NULL OR actual_operation_end > actual_operation_start)
                AND (actual_operation_end IS NULL OR actual_operation_end > %s)
                AND (%s::timestamp IS NULL OR actual_operation_start < %s) LIMIT 1''',
                [b.dock_id.id, b.id, start, end or None, end or None])
            if self.env.cr.fetchone():
                raise ValidationError(_('Actual operation intervals cannot overlap on the same physical dock.'))

    def _operation_event(self, kind, old_state, reason=False, details=None):
        self.ensure_one()
        self._validate_actual_times()
        self._validate_actual_overlap()
        return self._event(kind, previous_state=old_state, reason=reason, details=details)

    def action_register_arrival(self):
        with self.env.cr.savepoint():
            self._operational_lock('gate_operator')
            for b in self:
                if b.state != 'confirmed':
                    raise ValidationError(_('Only confirmed appointments can register arrival.'))
                if not (b.vehicle_registration or '').strip():
                    raise ValidationError(_('Vehicle registration is required.'))
                b._capture_policy()
                b._operational_write(dict(state='arrived', actual_arrival=fields.Datetime.now(), arrival_registered_by_id=self.env.uid))
                b._operation_event('arrived', 'confirmed')
        return True

    def _start_exceptions(self, now):
        self.ensure_one()
        schedule = self.env['gt.dock.schedule'].search([('warehouse_id', '=', self.warehouse_id.id)], limit=1)
        codes = []
        if not schedule or not schedule.covers_interval(now, now + timedelta(microseconds=1)):
            codes.append('outside_working_hours')
        if self.sudo().search_count([('id', '!=', self.id), ('dock_id', '=', self.dock_id.id),
                ('state', 'in', self._reservation_states()), ('planned_start', '<=', now), ('planned_end', '>', now)], limit=1):
            codes.append('another_planned_slot')
        return codes

    def _validate_start_stock(self):
        self.ensure_one()
        links = self.picking_link_ids
        links._validate_links(reserving=True, check_state=False)
        for p in links.picking_id:
            p.check_access('read')
            if p.state == 'cancel' and (self.picking_acknowledgments or {}).get(str(p.id)) != self._picking_issue_token(p):
                raise ValidationError(_('A cancelled linked transfer requires a manager acknowledgment before starting.'))

    def _picking_issue_token(self, picking):
        return '%s:%s' % (picking.state, picking.write_date.isoformat() if picking.write_date else '')

    def action_start_operation(self, authorization_reason=False):
        if authorization_reason and not isinstance(authorization_reason, str):
            raise ValidationError(_('Supply a meaningful authorization reason.'))
        with self.env.cr.savepoint():
            self._operational_lock('operator')
            now = fields.Datetime.now()
            for b in self:
                if b.state != 'arrived':
                    raise ValidationError(_('Only arrived vehicles can start an operation.'))
                dock = b.dock_id
                if (not dock or dock.company_id != b.company_id or dock.warehouse_id != b.warehouse_id
                        or b.warehouse_id.company_id != b.company_id or not dock.active
                        or not b.warehouse_id.active or dock.operation_type not in ('both', b.operation_type)):
                    raise ValidationError(_('An active compatible dock and warehouse are required.'))
                if self.env['gt.dock.block'].sudo().search_count([('dock_id', '=', dock.id),
                        ('start_datetime', '<=', now), ('end_datetime', '>', now)], limit=1):
                    raise ValidationError(_('Effective maintenance prevents operation start.'))
                if self.sudo().search_count([('dock_id', '=', dock.id), ('state', '=', 'in_progress')], limit=1):
                    raise ValidationError(_('This physical dock is occupied. Wait for operation completion.'))
                b._validate_start_stock()
                codes = b._start_exceptions(now)
                if codes:
                    b._require_operational_role('manager')
                    if not (authorization_reason or '').strip():
                        raise ValidationError(_('Starting outside working hours or in another planned slot requires a manager reason.'))
                    b._event('operational_start_authorized', previous_state='arrived', reason=authorization_reason.strip(), details={'exceptions': codes})
                b._operational_write(dict(state='in_progress', actual_operation_start=now, operation_started_by_id=self.env.uid,
                    start_exception_reason=authorization_reason.strip() if codes else False, start_exception_codes=codes))
                b._operation_event('operation_started', 'arrived')
        return True

    def action_complete_operation(self):
        with self.env.cr.savepoint():
            self._operational_lock('operator')
            for b in self:
                if b.state != 'in_progress' or not b.actual_operation_start:
                    raise ValidationError(_('Only the occupying in-progress appointment can complete.'))
                occupants = self.sudo().search([('dock_id', '=', b.dock_id.id), ('state', '=', 'in_progress')])
                if occupants.ids != [b.id]:
                    raise ValidationError(_('This appointment does not own the physical dock occupancy.'))
                b._operational_write(dict(state='operation_completed', actual_operation_end=fields.Datetime.now(), operation_completed_by_id=self.env.uid))
                b._operation_event('operation_completed', 'in_progress')
        return True

    def action_register_departure(self):
        with self.env.cr.savepoint():
            self._operational_lock('gate_operator')
            for b in self:
                if b.state != 'operation_completed' or b.actual_departure:
                    raise ValidationError(_('Complete the physical operation before registering departure.'))
                b._operational_write(dict(state='departed', actual_departure=fields.Datetime.now(), departure_registered_by_id=self.env.uid))
                b._operation_event('departed', 'operation_completed')
        return True

    def action_no_show(self, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError(_('A no-show closure reason is required.'))
        with self.env.cr.savepoint():
            self._operational_lock('manager')
            for b in self:
                b._capture_policy()
                if not b.operational_metrics()[b.id]['is_no_show_candidate']:
                    raise ValidationError(_('Only confirmed vehicles without arrival after the no-show grace may be closed.'))
                b._operational_write(dict(state='no_show', no_show_datetime=fields.Datetime.now(), no_show_by_id=self.env.uid, no_show_reason=reason.strip()))
                b._operation_event('no_show', 'confirmed', reason.strip())
        return True

    def action_acknowledge_picking(self, picking_id, reason):
        self.ensure_one()
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError(_('An exception acknowledgment reason is required.'))
        with self.env.cr.savepoint():
            self._operational_lock('manager')
            picking = self.env['stock.picking'].browse(picking_id)
            picking.check_access('read')
            if self.state not in self._picking_exclusivity_states() or picking not in self.picking_link_ids.picking_id or picking.state != 'cancel':
                raise ValidationError(_('Select a currently cancelled transfer linked to this active appointment.'))
            self.picking_link_ids._validate_links(reserving=True, check_state=False)
            token = self._picking_issue_token(picking)
            acknowledgments = dict(self.picking_acknowledgments or {})
            if acknowledgments.get(str(picking.id)) == token:
                return True
            acknowledgments[str(picking.id)] = token
            self._operational_write({'picking_acknowledgments': acknowledgments})
            self._event('exception_acknowledged', previous_state=self.state, reason=reason.strip(),
                details={'picking_reference': picking.name, 'issue': token})
        return True

    def _apply_correction(self, values, reason, snapshot):
        self.ensure_one()
        with self.env.cr.savepoint():
            self._operational_lock('manager')
            if self.state not in ('arrived', 'in_progress', 'operation_completed', 'departed'):
                raise ValidationError(_('Corrections require an existing physical lifecycle.'))
            if snapshot != self._correction_snapshot():
                raise ValidationError(_('This appointment has changed. Reopen the correction dialog.'))
            if not isinstance(reason, str) or not reason.strip():
                raise ValidationError(_('A correction reason is required.'))
            if set(values) - set(TIMES + IDENTITY):
                raise ValidationError(_('Only existing actual timestamps and limited vehicle/driver/carrier identity may be corrected.'))
            values = dict(values)
            for key in TIMES:
                if key in values:
                    values[key] = fields.Datetime.to_datetime(values[key]) or False
                    if bool(values[key]) != bool(self[key]):
                        raise ValidationError(_('A correction cannot fabricate or remove a lifecycle stage.'))
            if 'vehicle_registration' in values:
                values['vehicle_registration'] = ' '.join((values['vehicle_registration'] or '').upper().split())
                if not values['vehicle_registration']:
                    raise ValidationError(_('Vehicle registration cannot be blank.'))
            changed = {k: v for k, v in values.items() if (self[k].id if k == 'carrier_id' else self[k]) != v}
            if not changed:
                raise ValidationError(_('The proposed correction changes nothing.'))
            before = self._operational_snapshot()
            if 'carrier_id' in values and values['carrier_id']:
                carrier = self.env['res.partner'].browse(values['carrier_id'])
                carrier.check_access('read')
                if carrier.company_id and carrier.company_id != self.company_id:
                    raise ValidationError(_('Carrier company must match the appointment.'))
            self._operational_write(dict(changed, correction_count=self.correction_count + 1))
            self._operation_event('corrected', self.state, reason.strip(),
                {'before': before, 'after': self._operational_snapshot(), 'changed_fields': sorted(changed)})
        return True

    def action_operational_wizard(self, operation):
        self.ensure_one()
        if operation not in ('start', 'no_show', 'acknowledge', 'correct'):
            raise ValidationError(_('Unknown operational workflow.'))
        self._require_operational_role('manager')
        self.check_access('write')
        model = 'gt.dock.correction.wizard' if operation == 'correct' else 'gt.dock.operation.wizard'
        values = {'booking_id': self.id}
        if operation != 'correct':
            values['operation'] = operation
        wizard = self.env[model].create(values)
        return dict(type='ir.actions.act_window', name=_('Review Vehicle Operation'), res_model=model,
            res_id=wizard.id, view_mode='form', target='new')

    def action_correction_wizard(self):
        return self.action_operational_wizard('correct')

    def action_start_authorization_wizard(self):
        return self.action_operational_wizard('start')

    def action_no_show_wizard(self):
        return self.action_operational_wizard('no_show')

    def action_picking_acknowledgment_wizard(self):
        return self.action_operational_wizard('acknowledge')

    @api.model
    def _validate_future_configuration(self, warehouses):
        super()._validate_future_configuration(warehouses)
        now = fields.Datetime.now()
        occupied = self.sudo().search([('warehouse_id', 'in', warehouses.ids), ('state', '=', 'in_progress')])
        for b in occupied:
            dock = b.dock_id
            if not dock.active or not b.warehouse_id.active or dock.operation_type not in ('both', b.operation_type):
                raise ValidationError(_('Configuration cannot invalidate a physically occupied dock.'))
            if self.env['gt.dock.block'].sudo().search_count([('dock_id', '=', dock.id), ('start_datetime', '<=', now), ('end_datetime', '>', now)], limit=1):
                raise ValidationError(_('Maintenance cannot become immediately effective on an occupied dock.'))

    def operational_metrics(self):
        """Read-only batch, one server cutoff, None for unavailable metrics.

        Refresh/re-read to advance live values. Detection creates no events.
        """
        return self._operational_metrics_at(fields.Datetime.now())

    def _operational_metrics_at(self, cutoff):
        """Private fixed-cutoff variant shared by workspace and notification batches."""
        self.check_access('read')
        occupants = self.search([('dock_id', 'in', self.dock_id.ids), ('state', '=', 'in_progress')])
        by_dock = {b.dock_id.id: b.id for b in occupants}
        occupied_docks = {dock.id for (dock,) in self.sudo()._read_group([
            ('dock_id', 'in', self.dock_id.ids), ('state', '=', 'in_progress')], ['dock_id'], [])}
        blocks = self.env['gt.dock.block'].search([('dock_id', 'in', self.dock_id.ids),
            ('start_datetime', '<=', cutoff), ('end_datetime', '>', cutoff)])
        blocked = set(blocks.dock_id.ids)
        Picking = self.env['stock.picking']
        cancelled = set()
        if Picking.has_access('read'):
            cancelled = set(Picking.search([('id', 'in', self.picking_link_ids.picking_id.ids), ('state', '=', 'cancel')]).ids)
        result = {}

        def minutes(left, right):
            return max(0.0, (right - left).total_seconds() / 60) if left and right else None

        legacy_schedules = self.env['gt.dock.schedule'].with_context(active_test=False).search([
            ('warehouse_id', 'in', self.filtered(lambda b: not b.policy_captured).warehouse_id.ids)])
        legacy_policy = {s.warehouse_id.id: dict(effective_late_grace=s.late_arrival_grace_minutes,
            effective_no_show_grace=s.no_show_grace_minutes, effective_waiting_threshold=s.waiting_alert_minutes)
            for s in legacy_schedules}
        for b in self:
            policy = {k: b[k] for k in POLICY} if b.policy_captured else legacy_policy.get(b.warehouse_id.id, {
                'effective_late_grace': 0, 'effective_no_show_grace': 0, 'effective_waiting_threshold': 30})
            arrival, start, end, departure = [b[k] for k in TIMES]
            waiting = minutes(arrival, start)
            live_waiting = minutes(arrival, cutoff) if b.state == 'arrived' else None
            live_overrun = minutes(b.planned_end, cutoff) if b.state == 'in_progress' else None
            late = bool(arrival and arrival > b.planned_start + timedelta(minutes=policy['effective_late_grace']))
            excessive = bool(live_waiting is not None and live_waiting >= policy['effective_waiting_threshold'])
            no_show = bool(b.state == 'confirmed' and not arrival and cutoff >= b.planned_start + timedelta(minutes=policy['effective_no_show_grace']))
            overdue = bool(b.state in ('confirmed', 'arrived') and not start and cutoff > b.planned_end)
            exceptions = []
            if late: exceptions.append('late_arrival')
            if start and start > b.planned_start: exceptions.append('delayed_start')
            if b.state == 'arrived': exceptions.append('vehicle_waiting')
            if excessive: exceptions.append('excessive_waiting')
            if no_show: exceptions.append('no_show_candidate')
            if live_overrun: exceptions.append('active_overrun')
            if end and end > b.planned_end: exceptions.append('completed_overrun')
            if overdue: exceptions.append('planned_slot_expired')
            if b.state == 'in_progress' and b.dock_id.id in blocked: exceptions.append('effective_maintenance_conflict')
            if b.state == 'operation_completed': exceptions.append('awaiting_departure')
            if set(b.picking_link_ids.picking_id.ids) & cancelled: exceptions.append('cancelled_linked_transfer')
            exceptions.extend(b.start_exception_codes or [])
            labels = {
                'late_arrival': _('Late vehicle arrival'), 'delayed_start': _('Operation started after planned start'),
                'vehicle_waiting': _('Vehicle waiting for operation'), 'excessive_waiting': _('Waiting threshold reached'),
                'no_show_candidate': _('No-show review due'), 'active_overrun': _('Physical dock operation overrun'),
                'completed_overrun': _('Completed operation exceeded planned end'), 'planned_slot_expired': _('Planned slot expired before operation start'),
                'effective_maintenance_conflict': _('Occupied dock now intersects effective maintenance'),
                'awaiting_departure': _('Operation completed; vehicle awaiting departure'),
                'cancelled_linked_transfer': _('Cancelled linked transfer requires review'),
                'outside_working_hours': _('Manager authorized start outside working hours'),
                'another_planned_slot': _('Manager authorized start during another planned slot'),
            }
            result[b.id] = dict(cutoff=fields.Datetime.to_string(cutoff), waiting_minutes=waiting,
                operation_duration_minutes=minutes(start, end), turnaround_minutes=minutes(arrival, departure),
                arrival_delay_minutes=minutes(b.planned_start, arrival), start_delay_minutes=minutes(b.planned_start, start),
                overrun_minutes=minutes(b.planned_end, end), live_waiting_minutes=live_waiting,
                live_operation_minutes=minutes(start, cutoff) if b.state == 'in_progress' else None,
                live_premises_minutes=minutes(arrival, cutoff) if arrival and not departure else None,
                live_overrun_minutes=live_overrun, is_late_arrival=late, is_excessive_waiting=excessive,
                waiting_threshold_breached=waiting is not None and waiting >= policy['effective_waiting_threshold'],
                is_dock_overrun=bool(live_overrun), is_no_show_candidate=no_show,
                is_overdue_not_started=overdue, has_operational_exception=bool(exceptions),
                operational_exceptions='; '.join(labels[code] for code in exceptions), exception_codes=exceptions,
                dock_occupied=b.dock_id.id in occupied_docks,
                occupying_booking_id=by_dock.get(b.dock_id.id, False),
                exception_identities=[f'{b.id}:{code}:1' for code in exceptions])
        return result

    @api.depends(*TIMES, *POLICY, 'state', 'planned_start', 'planned_end', 'policy_captured', 'dock_id', 'start_exception_codes')
    @api.depends_context('uid')
    def _compute_operational_metrics(self):
        metrics = self.operational_metrics()
        names = [k for k, f in self._fields.items() if f.compute == '_compute_operational_metrics']
        for b in self:
            for name in names:
                b[name] = metrics[b.id][name] if metrics[b.id][name] is not None else False

    @api.model
    def _search_live(self, kind, operator, value):
        if operator not in ('in', 'not in', '=', '!='):
            return NotImplemented
        positive = bool(value) if operator in ('=', '!=') else True in value
        if operator in ('!=', 'not in'): positive = not positive
        now = fields.Datetime.now()
        if kind == 'overrun':
            domain = Domain([('state', '=', 'in_progress'), ('planned_end', '<', now)])
        elif kind == 'overdue':
            domain = Domain([('state', 'in', ['confirmed', 'arrived']), ('planned_end', '<', now)])
        elif kind == 'late':
            self.flush_model(['actual_arrival', 'planned_start', 'effective_late_grace'])
            query = self._search([('actual_arrival', '!=', False)])
            query.add_where(SQL("actual_arrival > planned_start + effective_late_grace * interval '1 minute'"))
            domain = Domain('id', 'in', query)
        else:
            state = 'confirmed' if kind == 'no_show' else 'arrived'
            field = 'planned_start' if kind == 'no_show' else 'actual_arrival'
            policy_field = 'effective_no_show_grace' if kind == 'no_show' else 'effective_waiting_threshold'
            self.flush_model([field, policy_field])
            query = self._search([('state', '=', state), ('policy_captured', '=', True)])
            query.add_where(SQL("%s <= %s - %s * interval '1 minute'", SQL.identifier(self._table, field), now, SQL.identifier(self._table, policy_field)))
            terms = [Domain('id', 'in', query)]
            schedules = self.env['gt.dock.schedule'].with_context(active_test=False).search([])
            for schedule in schedules:
                grace = schedule.no_show_grace_minutes if kind == 'no_show' else schedule.waiting_alert_minutes
                terms.append(Domain([('policy_captured', '=', False), ('warehouse_id', '=', schedule.warehouse_id.id),
                    ('state', '=', state), (field, '<=', now - timedelta(minutes=grace))]))
            domain = Domain.OR(terms)
        return domain if positive else ~domain

    @api.model
    def _search_late(self, operator, value): return self._search_live('late', operator, value)
    @api.model
    def _search_waiting(self, operator, value): return self._search_live('waiting', operator, value)
    @api.model
    def _search_no_show(self, operator, value): return self._search_live('no_show', operator, value)
    @api.model
    def _search_overrun(self, operator, value): return self._search_live('overrun', operator, value)
    @api.model
    def _search_overdue(self, operator, value): return self._search_live('overdue', operator, value)
    @api.model
    def _search_exception(self, operator, value):
        if operator not in ('=', '!=', 'in', 'not in'):
            return NotImplemented
        self.flush_model(['actual_operation_start', 'actual_operation_end', 'planned_start', 'planned_end'])
        historical = self._search([('actual_operation_start', '!=', False)])
        historical.add_where(SQL('actual_operation_start > planned_start OR actual_operation_end > planned_end'))
        # Maintenance and transfer queries preserve caller rules. Hidden stock
        # details never enter queues or public service results.
        now = fields.Datetime.now()
        maintenance = self.env['gt.dock.block']._read_group([
            ('start_datetime', '<=', now), ('end_datetime', '>', now)], ['dock_id'], [])
        terms = [Domain('id', 'in', historical),
            Domain([('state', '=', 'in_progress'), ('dock_id', 'in', [dock.id for (dock,) in maintenance])])]
        if self.env['stock.picking'].has_access('read'):
            cancelled = self.env['stock.picking']._search([('state', '=', 'cancel')])
            terms.append(Domain('picking_link_ids.picking_id', 'in', cancelled))
        domain = Domain.OR([Domain('is_late_arrival', '=', True), Domain('is_no_show_candidate', '=', True),
            Domain('is_dock_overrun', '=', True), Domain('is_overdue_not_started', '=', True),
            Domain('state', 'in', ['arrived', 'operation_completed']), Domain('start_exception_reason', '!=', False),
            *terms])
        positive = bool(value) if operator in ('=', '!=') else True in value
        if operator in ('!=', 'not in'): positive = not positive
        return domain if positive else ~domain


class OperationalEvent(models.Model):
    _inherit = 'gt.dock.event'

    operational_snapshot = fields.Json(readonly=True)
    details = fields.Json(readonly=True)


class OperationalDoor(models.Model):
    _inherit = 'gt.dock.door'

    current_booking_id = fields.Many2one('gt.dock.booking', compute='_compute_occupancy')
    is_occupied = fields.Boolean(compute='_compute_occupancy')
    is_currently_blocked = fields.Boolean(compute='_compute_occupancy')
    is_within_working_hours = fields.Boolean(compute='_compute_occupancy')

    @api.depends_context('uid')
    def _compute_occupancy(self):
        self.check_access('read')
        now = fields.Datetime.now()
        occupants = self.env['gt.dock.booking'].search([('dock_id', 'in', self.ids), ('state', '=', 'in_progress')])
        by_dock = {b.dock_id.id: b for b in occupants}
        occupied_docks = {dock.id for (dock,) in self.env['gt.dock.booking'].sudo()._read_group([
            ('dock_id', 'in', self.ids), ('state', '=', 'in_progress')], ['dock_id'], [])}
        blocked = set(self.env['gt.dock.block'].search([('dock_id', 'in', self.ids),
            ('start_datetime', '<=', now), ('end_datetime', '>', now)]).dock_id.ids)
        schedules = self.env['gt.dock.schedule'].search([('warehouse_id', 'in', self.warehouse_id.ids)])
        working = {s.warehouse_id.id: s.covers_interval(now, now + timedelta(microseconds=1)) for s in schedules}
        for dock in self:
            dock.current_booking_id = by_dock.get(dock.id, False)
            dock.is_occupied = dock.id in occupied_docks
            dock.is_currently_blocked = dock.id in blocked
            dock.is_within_working_hours = working.get(dock.warehouse_id.id, False)

    def write(self, vals):
        if 'location_id' in vals:
            self._require_manager()
            self.check_access('write')
            self._lock_warehouses(self.warehouse_id)
            changed = self.filtered(lambda d: d.location_id.id != vals['location_id'])
            if self.env['gt.dock.booking'].sudo().search_count([('dock_id', 'in', changed.ids), ('state', '=', 'in_progress')], limit=1):
                raise ValidationError(_('An occupied dock cannot be physically remapped.'))
        return super().write(vals)
