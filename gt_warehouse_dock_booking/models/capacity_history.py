from datetime import datetime, timezone, timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError


class CapacityRevision(models.Model):
    _name = 'gt.dock.capacity.revision'
    _description = 'Immutable effective warehouse dock capacity configuration'
    _order = 'effective_at, id'

    company_id = fields.Many2one('res.company', required=True, index=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, index=True, ondelete='restrict')
    effective_at = fields.Datetime(required=True, index=True)
    configuration = fields.Json(required=True)
    _identity = models.Constraint('UNIQUE(warehouse_id, effective_at)', 'Capacity revision identity must be unique.')

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Capacity revisions are generated only by protected configuration workflows.')

    def write(self, vals):
        raise AccessError('Capacity revisions are immutable.')

    def unlink(self):
        raise AccessError('Capacity revisions are immutable.')

    @api.model
    def _capture(self, warehouses, baseline_only=False):
        # Caller holds the same persistent warehouse lock as all configuration changes.
        # Narrow sudo writes only immutable snapshots; analytics never uses sudo.
        History = self.sudo()
        for wh in warehouses:
            previous = History.search([('warehouse_id', '=', wh.id)], order='effective_at desc', limit=1)
            if baseline_only and previous:
                continue
            schedule = self.env['gt.dock.schedule'].sudo().with_context(active_test=False).search([('warehouse_id', '=', wh.id)], limit=1)
            docks = self.env['gt.dock.door'].sudo().with_context(active_test=False).search([('warehouse_id', '=', wh.id)])
            blocks = self.env['gt.dock.block'].sudo().search([('warehouse_id', '=', wh.id)])
            config = dict(timezone=schedule.timezone if schedule else None,
                working=[(int(l.weekday), l.opening_time, l.closing_time) for l in schedule.line_ids if l.active] if schedule.active else [],
                docks={str(d.id): dict(active=d.active, code=d.code, operation_type=d.operation_type, location_id=d.location_id.id) for d in docks},
                blocks=[dict(dock_id=b.dock_id.id, start=fields.Datetime.to_string(b.start_datetime), end=fields.Datetime.to_string(b.end_datetime)) for b in blocks])
            if previous and previous.configuration == config:
                continue
            stamp = datetime.now(timezone.utc).replace(tzinfo=None)
            if previous and stamp <= previous.effective_at:
                stamp = previous.effective_at + timedelta(microseconds=1)
            super(CapacityRevision, History).create(dict(company_id=wh.company_id.id, warehouse_id=wh.id,
                effective_at=stamp, configuration=config))

    @api.model
    def _initialize(self):
        warehouses = self.env['gt.dock.door'].sudo().with_context(active_test=False).search([]).warehouse_id
        for company in warehouses.company_id:
            scoped = self.sudo().with_context(allowed_company_ids=[company.id])
            subset = warehouses.filtered(lambda w: w.company_id == company)
            scoped.env['gt.dock.door']._lock_warehouses(subset)
            scoped._capture(subset, baseline_only=True)
