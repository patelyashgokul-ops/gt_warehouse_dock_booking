import re

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError


class DockConfiguration(models.AbstractModel):
    _name = 'gt.dock.configuration.mixin'
    _description = 'Dock configuration authorization and transaction serialization'

    def _notify_get_recipients(self, message, **kwargs):
        # Phase 1 chatter is an internal audit trail. Email/Inbox notifications are
        # deliberately deferred to Phase 4, including validation of recipient scope.
        return []

    def _require_manager(self):
        if not self.env.su and not self.env.user.has_group('gt_warehouse_dock_booking.group_dock_manager'):
            raise AccessError(_('Only Dock Managers may change dock configuration.'))

    def _lock_warehouses(self, warehouses):
        """UPDATE is essential under repeatable read; never catch serialization errors here.

        All callers lock warehouses in ascending ID order before any dock resource.
        SQL touches only an internal revision after access to the resource was checked.
        """
        warehouses.check_access('read')
        for warehouse in warehouses.sorted('id'):
            if warehouse.company_id not in self.env.companies:
                raise AccessError(_('The warehouse is outside your active companies.'))
            self.env.cr.execute(
                'UPDATE stock_warehouse SET gt_dock_revision = COALESCE(gt_dock_revision, 0) + 1 WHERE id = %s',
                [warehouse.id],
            )
        warehouses.invalidate_recordset(['gt_dock_revision'])

    @api.model_create_multi
    def create(self, vals_list):
        self._require_manager()
        self.check_access('create')
        default_warehouse = self.default_get(['warehouse_id']).get('warehouse_id')
        vals_list = [dict(v, warehouse_id=v.get('warehouse_id', default_warehouse))
                     if self._name != 'gt.dock.schedule.line' else v for v in vals_list]
        warehouses = self.env['stock.warehouse'].browse(
            sorted({v['warehouse_id'] for v in vals_list if v.get('warehouse_id')})
        )
        self._lock_warehouses(warehouses)
        with self.env.cr.savepoint():
            records = super().create(vals_list)
            self.env['gt.dock.booking']._validate_future_configuration(records.warehouse_id)
            self.env['gt.dock.capacity.revision']._capture(records.warehouse_id)
            return records

    def write(self, vals):
        self._require_manager()
        self.check_access('write')
        if 'company_id' in vals and any(r.company_id.id != vals['company_id'] for r in self):
            raise ValidationError(_('Configuration company cannot be reassigned; archive and create a new record.'))
        if 'warehouse_id' in vals and any(r.warehouse_id.id != vals['warehouse_id'] for r in self):
            raise ValidationError(_('Configuration warehouse cannot be reassigned; archive and create a new record.'))
        self._lock_warehouses(self.warehouse_id)
        with self.env.cr.savepoint():
            self.env['gt.dock.capacity.revision']._capture(self.warehouse_id, baseline_only=True)
            result = super().write(vals)
            self.env['gt.dock.booking']._validate_future_configuration(self.warehouse_id)
            self.env['gt.dock.capacity.revision']._capture(self.warehouse_id)
            return result

    def unlink(self):
        self._require_manager()
        raise AccessError(_('Preserve configuration history: archive records instead of deleting them.'))


class StockWarehouse(models.Model):
    _inherit = 'stock.warehouse'

    gt_dock_revision = fields.Integer(default=0, readonly=True, copy=False, groups='base.group_system')

    @api.model_create_multi
    def create(self, vals_list):
        if 'default_gt_dock_revision' in self.env.context or any('gt_dock_revision' in vals for vals in vals_list):
            raise AccessError(_('The dock resource revision is internal.'))
        return super().create(vals_list)

    def write(self, vals):
        if 'gt_dock_revision' in vals:
            raise AccessError(_('The dock resource revision is internal.'))
        if {'active', 'company_id', 'view_location_id'} & vals.keys():
            self.check_access('write')
        if 'active' in vals:
            self.check_access('write')
            self.env['gt.dock.door']._lock_warehouses(self)
            if not vals['active'] and self.env['gt.dock.door'].sudo().search_count([('warehouse_id', 'in', self.ids)]):
                raise ValidationError(_('Archive the active dock doors before archiving their warehouse.'))
        if {'company_id', 'view_location_id'} & vals.keys():
            # Narrow sudo: integrity check only, never returns hidden configuration data.
            for model in ('gt.dock.door', 'gt.dock.schedule'):
                if self.env[model].sudo().with_context(active_test=False).search_count([('warehouse_id', 'in', self.ids)]):
                    raise ValidationError(_('A warehouse with dock configuration cannot change company or root location.'))
        return super().write(vals)


class StockLocation(models.Model):
    _inherit = 'stock.location'

    def write(self, vals):
        if {'company_id', 'location_id', 'usage'} & vals.keys():
            self.check_access('write')
            # Include ancestors: moving an ancestor must not invalidate a mapped dock.
            descendants = self.sudo().with_context(active_test=False).search([('id', 'child_of', self.ids)])
            warehouses = self.env['stock.warehouse'].sudo().with_context(active_test=False).search([
                ('view_location_id', 'parent_of', descendants.ids)])
            self.env['gt.dock.door']._lock_warehouses(warehouses)
            if self.env['gt.dock.door'].sudo().with_context(active_test=False).search_count([('location_id', 'in', descendants.ids)]):
                raise ValidationError(_('Locations mapped to docks and their ancestors cannot be reparented or change company/type.'))
        return super().write(vals)


class DockDoor(models.Model):
    _name = 'gt.dock.door'
    _description = 'Physical Dock Door'
    _inherit = ['gt.dock.configuration.mixin', 'mail.thread']
    _check_company_auto = True
    _order = 'sequence, code, id'
    _mail_post_access = 'write'

    name = fields.Char(required=True, tracking=True)
    code = fields.Char(required=True, tracking=True, copy=False)
    active = fields.Boolean(default=True, tracking=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company, tracking=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, ondelete='restrict', tracking=True)
    operation_type = fields.Selection([('loading', 'Loading'), ('unloading', 'Unloading'), ('both', 'Both')], required=True, default='both', tracking=True)
    location_id = fields.Many2one('stock.location', check_company=True, ondelete='restrict', tracking=True)
    sequence = fields.Integer(default=10)
    notes = fields.Text()

    _code_warehouse_uniq = models.Constraint('UNIQUE(warehouse_id, code)', 'Dock code must be unique per warehouse, including archived doors.')
    _location_uniq = models.Constraint('UNIQUE(location_id)', 'A physical stock location can be mapped to only one dock, including archived doors.')

    @api.model
    def _normalize_code(self, code):
        code = (code or '').strip().upper()
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9_-]{0,31}', code):
            raise ValidationError(_('Dock code must contain 1–32 letters, digits, hyphens or underscores and start with a letter or digit.'))
        return code

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([dict(v, code=self._normalize_code(v.get('code'))) for v in vals_list])

    def write(self, vals):
        if 'code' in vals:
            vals = dict(vals, code=self._normalize_code(vals['code']))
        if 'location_id' in vals:
            self._require_manager()
            self.check_access('write')
            self._lock_warehouses(self.warehouse_id)
            changed = self.filtered(lambda d: d.location_id.id != vals['location_id'])
            if self.env['gt.dock.booking'].sudo().search_count([
                    ('dock_id', 'in', changed.ids), ('state', 'in', self.env['gt.dock.booking']._reservation_states()),
                    ('planned_end', '>', fields.Datetime.now())]):
                raise ValidationError(_('Resolve future confirmed appointments before changing the physical dock mapping.'))
        return super().write(vals)

    @api.constrains('company_id', 'warehouse_id', 'location_id', 'active', 'name')
    def _validate_door(self):
        for dock in self:
            if not dock.name.strip():
                raise ValidationError(_('Dock name cannot be blank.'))
            if dock.company_id != dock.warehouse_id.company_id:
                raise ValidationError(_('Dock and warehouse must belong to the same company.'))
            if dock.active and not dock.warehouse_id.active:
                raise ValidationError(_('An active dock requires an active warehouse.'))
            loc = dock.location_id
            if loc and (loc.company_id != dock.company_id or loc.usage != 'internal' or not self.env['stock.location'].search_count([
                    ('id', '=', loc.id), ('id', 'child_of', dock.warehouse_id.view_location_id.id)])):
                raise ValidationError(_('Dock location must be an internal location in this warehouse and company.'))

    def is_blocked(self, start, end):
        self.ensure_one()
        self.check_access('read')
        return self.env['gt.dock.block'].is_dock_blocked(self, start, end)
