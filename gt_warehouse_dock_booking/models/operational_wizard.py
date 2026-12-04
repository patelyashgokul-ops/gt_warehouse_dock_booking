from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from .operations import TIMES, IDENTITY


class OperationalWizard(models.TransientModel):
    _name = 'gt.dock.operation.wizard'
    _description = 'Authorize Vehicle Operation'

    booking_id = fields.Many2one('gt.dock.booking', required=True, readonly=True, ondelete='cascade')
    company_id = fields.Many2one(related='booking_id.company_id')
    state = fields.Selection(related='booking_id.state')
    planned_start = fields.Datetime(related='booking_id.planned_start')
    planned_end = fields.Datetime(related='booking_id.planned_end')
    operation = fields.Selection([('start', 'Authorize Exceptional Start'), ('no_show', 'Close No-show'),
        ('acknowledge', 'Acknowledge Cancelled Transfer')], required=True, readonly=True)
    picking_id = fields.Many2one('stock.picking')
    reason = fields.Text(required=True, default=' ')

    @api.model_create_multi
    def create(self, vals_list):
        self.env['gt.dock.booking']._require_operational_role('manager')
        for v in vals_list:
            if set(v) - {'booking_id', 'operation', 'picking_id', 'reason'}:
                raise AccessError(_('Only the appointment, operation, transfer and reason may be supplied.'))
            b = self.env['gt.dock.booking'].browse(v.get('booking_id', self.env.context.get('default_booking_id')))
            b.check_access('write')
            if not b:
                raise ValidationError(_('Select an appointment.'))
        return super().create(vals_list)

    def write(self, vals):
        self.env['gt.dock.booking']._require_operational_role('manager')
        self.booking_id.check_access('write')
        if set(vals) - {'reason', 'picking_id'}:
            raise AccessError(_('The operation and appointment cannot be changed in this dialog.'))
        return super().write(vals)

    def action_apply(self):
        self.ensure_one()
        self.check_access('read')
        if self.operation == 'start':
            self.booking_id.action_start_operation(self.reason)
        elif self.operation == 'no_show':
            self.booking_id.action_no_show(self.reason)
        elif self.operation == 'acknowledge':
            self.booking_id.action_acknowledge_picking(self.picking_id.id, self.reason)
        return {'type': 'ir.actions.act_window_close'}


class CorrectionWizard(models.TransientModel):
    _name = 'gt.dock.correction.wizard'
    _description = 'Correct Audited Vehicle Data'

    booking_id = fields.Many2one('gt.dock.booking', required=True, readonly=True, ondelete='cascade')
    company_id = fields.Many2one(related='booking_id.company_id')
    state = fields.Selection(related='booking_id.state')
    original_snapshot = fields.Text(readonly=True, required=True)
    original_values = fields.Json(readonly=True)
    current_metrics = fields.Json(readonly=True)
    proposed_metrics = fields.Json(compute='_compute_proposed_metrics')
    original_arrival = fields.Datetime(compute='_compute_review')
    original_start = fields.Datetime(compute='_compute_review')
    original_end = fields.Datetime(compute='_compute_review')
    original_departure = fields.Datetime(compute='_compute_review')
    original_vehicle = fields.Char(compute='_compute_review')
    current_waiting = fields.Float(compute='_compute_review', digits=(16, 2))
    current_operation = fields.Float(compute='_compute_review', digits=(16, 2))
    current_turnaround = fields.Float(compute='_compute_review', digits=(16, 2))
    proposed_waiting = fields.Float(compute='_compute_review', digits=(16, 2))
    proposed_operation = fields.Float(compute='_compute_review', digits=(16, 2))
    proposed_turnaround = fields.Float(compute='_compute_review', digits=(16, 2))
    actual_arrival = fields.Datetime()
    actual_operation_start = fields.Datetime()
    actual_operation_end = fields.Datetime()
    actual_departure = fields.Datetime()
    vehicle_registration = fields.Char()
    driver_name = fields.Char()
    driver_phone = fields.Char()
    carrier_id = fields.Many2one('res.partner')
    reason = fields.Text(required=True, default=' ')

    @api.depends('original_values', 'current_metrics', 'proposed_metrics')
    def _compute_review(self):
        for wizard in self:
            original = wizard.original_values or {}
            for target, source in [('original_arrival', 'actual_arrival'), ('original_start', 'actual_operation_start'),
                    ('original_end', 'actual_operation_end'), ('original_departure', 'actual_departure')]:
                wizard[target] = original.get(source) or False
            wizard.original_vehicle = original.get('vehicle_registration') or False
            current = wizard.current_metrics or {}
            proposed = wizard.proposed_metrics or {}
            for suffix, key, proposed_key in [('waiting','waiting_minutes','waiting_minutes'),
                    ('operation','operation_duration_minutes','operation_minutes'), ('turnaround','turnaround_minutes','turnaround_minutes')]:
                wizard['current_'+suffix] = current.get(key) or False
                wizard['proposed_'+suffix] = proposed.get(proposed_key) or False

    @api.depends(*TIMES)
    def _compute_proposed_metrics(self):
        for wizard in self:
            def duration(left, right):
                return (right - left).total_seconds() / 60 if left and right else None
            wizard.proposed_metrics = dict(waiting_minutes=duration(wizard.actual_arrival, wizard.actual_operation_start),
                operation_minutes=duration(wizard.actual_operation_start, wizard.actual_operation_end),
                turnaround_minutes=duration(wizard.actual_arrival, wizard.actual_departure))

    @api.model_create_multi
    def create(self, vals_list):
        self.env['gt.dock.booking']._require_operational_role('manager')
        controlled = set(self._fields) - set(TIMES + IDENTITY + ('booking_id', 'reason'))
        if any('default_' + k in self.env.context for k in controlled):
            raise AccessError(_('Correction snapshots are generated by the server.'))
        values = []
        for v in vals_list:
            if set(v) - set(TIMES + IDENTITY + ('booking_id', 'reason')):
                raise AccessError(_('Correction snapshots are generated by the server.'))
            b = self.env['gt.dock.booking'].browse(v.get('booking_id', self.env.context.get('default_booking_id')))
            b.check_access('write')
            if not b or b.state not in ('arrived', 'in_progress', 'operation_completed', 'departed'):
                raise ValidationError(_('Select an appointment with an existing physical lifecycle.'))
            current = {k: b[k].id if k == 'carrier_id' else b[k] for k in TIMES + IDENTITY}
            current.update(v, booking_id=b.id, original_snapshot=b._correction_snapshot(),
                original_values=b._operational_snapshot(), current_metrics=b.operational_metrics()[b.id])
            values.append(current)
        return super().create(values)

    def write(self, vals):
        self.env['gt.dock.booking']._require_operational_role('manager')
        self.booking_id.check_access('write')
        if set(vals) - set(TIMES + IDENTITY + ('reason',)):
            raise AccessError(_('The original correction snapshot is immutable.'))
        return super().write(vals)

    def action_apply(self):
        self.ensure_one()
        self.check_access('read')
        values = {k: self[k].id if k == 'carrier_id' else self[k] for k in TIMES + IDENTITY}
        self.booking_id._apply_correction(values, self.reason, self.original_snapshot)
        return {'type': 'ir.actions.act_window_close'}
