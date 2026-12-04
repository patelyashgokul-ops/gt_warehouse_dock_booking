from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


class DockBlock(models.Model):
    _name = 'gt.dock.block'
    _description = 'Dock Maintenance / Unavailable Period'
    _inherit = ['gt.dock.configuration.mixin', 'mail.thread']
    _check_company_auto = True
    _order = 'start_datetime desc, id desc'
    _mail_post_access = 'write'

    name = fields.Char(required=True, tracking=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company, tracking=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, ondelete='restrict', tracking=True)
    dock_id = fields.Many2one('gt.dock.door', required=True, check_company=True, ondelete='restrict', tracking=True)
    start_datetime = fields.Datetime(required=True, tracking=True, index=True)
    end_datetime = fields.Datetime(required=True, tracking=True, index=True)
    reason_type = fields.Selection([(v, v.title()) for v in ('maintenance', 'cleaning', 'inspection', 'operational', 'other')], required=True, default='maintenance', tracking=True)
    reason = fields.Text(required=True, tracking=True)
    active = fields.Boolean(default=True, tracking=True)

    _range_valid = models.Constraint('CHECK(end_datetime > start_datetime)', 'Maintenance end must be after start.')
    _dock_interval_index = models.Index('(dock_id, active, start_datetime, end_datetime)')

    @api.constrains('company_id', 'warehouse_id', 'dock_id', 'start_datetime', 'end_datetime', 'reason', 'name', 'active')
    def _validate_block(self):
        for block in self:
            if block.company_id != block.warehouse_id.company_id or block.warehouse_id != block.dock_id.warehouse_id or block.company_id != block.dock_id.company_id:
                raise ValidationError(_('Maintenance company, warehouse and dock must match.'))
            if not block.reason.strip() or not block.name.strip():
                raise ValidationError(_('Maintenance requires a meaningful name and reason.'))
            if block.end_datetime <= block.start_datetime:
                raise ValidationError(_('Maintenance end must be after start.'))
            if block.active and self.with_context(active_test=False).search_count([
                    ('id', '!=', block.id), ('dock_id', '=', block.dock_id.id), ('active', '=', True),
                    ('start_datetime', '<', block.end_datetime), ('end_datetime', '>', block.start_datetime)]):
                raise ValidationError(_('Active maintenance periods on the same dock cannot overlap.'))

    @api.model
    def is_dock_blocked(self, dock, start, end):
        dock.ensure_one()
        dock.check_access('read')
        start, end = self.env['gt.dock.schedule']._validated_interval(start, end)
        return bool(self.search_count([('dock_id', '=', dock.id), ('active', '=', True),
                                       ('start_datetime', '<', end), ('end_datetime', '>', start)]))
