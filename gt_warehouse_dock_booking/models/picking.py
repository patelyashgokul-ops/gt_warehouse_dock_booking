from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain

from .booking import ROLES


class DockBookingPicking(models.Model):
    _name = 'gt.dock.booking.picking'
    _description = 'Dock Appointment Transfer Link'
    _check_company_auto = True

    booking_id = fields.Many2one('gt.dock.booking', required=True, check_company=True, ondelete='restrict', index=True)
    picking_id = fields.Many2one('stock.picking', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='booking_id.company_id', store=True, index=True)
    picking_reference = fields.Char(readonly=True)

    _pair_unique = models.Constraint('UNIQUE(booking_id, picking_id)', 'This transfer is already linked to this appointment.')

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if self.env.su or domain.is_false():
            return domain
        return domain & Domain('booking_id', 'any!', self.env['gt.dock.booking']._search([]))

    @api.model_create_multi
    def create(self, vals_list):
        self.env['gt.dock.booking']._require_scheduler()
        self.check_access('create')
        defaults = self.default_get(['booking_id', 'picking_id'])
        values = [dict(defaults, **v) for v in vals_list]
        if any({'company_id', 'picking_reference'} & v.keys() for v in values) or any('default_' + k in self.env.context for k in ('company_id', 'picking_reference')):
            raise AccessError(_('Link company and historical reference are generated internally.'))
        bookings = self.env['gt.dock.booking'].browse(sorted({v.get('booking_id') for v in values if v.get('booking_id')}))
        with self.env.cr.savepoint():
            bookings._lock()
            if any(b.state != 'draft' for b in bookings):
                raise ValidationError(_('Transfer links can only be changed on draft appointments.'))
            for v in values:
                picking = self.env['stock.picking'].browse(v.get('picking_id'))
                picking.check_access('read')
                v['picking_reference'] = picking.name
            links = super().create(values)
            links._validate_links()
            return links

    def write(self, vals):
        raise AccessError(_('Remove the draft link and add a new one instead of changing its identity.'))

    def unlink(self):
        self.env['gt.dock.booking']._require_scheduler()
        self.check_access('unlink')
        with self.env.cr.savepoint():
            self.booking_id._lock()
            if any(b.state != 'draft' for b in self.booking_id):
                raise ValidationError(_('Historical transfer links cannot be removed.'))
            return super().unlink()

    @api.constrains('booking_id', 'picking_id')
    def _validate_links(self, reserving=False, check_state=True):
        for link in self:
            b, p = link.booking_id, link.picking_id
            p.check_access('read')
            code = 'incoming' if b.operation_type == 'unloading' else 'outgoing'
            if p.company_id != b.company_id or p.picking_type_id.warehouse_id != b.warehouse_id or p.picking_type_id.code != code:
                raise ValidationError(_('Select a transfer of the correct operation, warehouse and company. Internal transfers are excluded.'))
            if check_state and p.state in ('done', 'cancel'):
                raise ValidationError(_('Completed or cancelled transfers cannot receive a new appointment reservation.'))
            if reserving and self.sudo().search_count([('picking_id', '=', p.id), ('booking_id', '!=', b.id), ('booking_id.state', 'in', b._picking_exclusivity_states())], limit=1):
                raise ValidationError(_('This transfer is already assigned to another active dock appointment.'))


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    gt_dock_booking_count = fields.Integer(compute='_compute_dock_booking_count', groups=ROLES+'group_dock_scheduler,'+ROLES+'group_dock_gate_operator,'+ROLES+'group_dock_operator')

    def _compute_dock_booking_count(self):
        links = self.env['gt.dock.booking.picking'].search([('picking_id', 'in', self.ids)])
        bookings = self.env['gt.dock.booking'].search([('id', 'in', links.booking_id.ids)])
        visible = set(bookings.ids)
        by_picking = {}
        for link in links:
            if link.booking_id.id in visible:
                by_picking.setdefault(link.picking_id.id, set()).add(link.booking_id.id)
        for p in self:
            p.gt_dock_booking_count = len(by_picking.get(p.id, set()))

    def action_view_dock_bookings(self):
        self.ensure_one()
        self.check_access('read')
        Booking = self.env['gt.dock.booking']
        Booking.check_access('read')
        bookings = Booking.search([('picking_link_ids.picking_id', '=', self.id)])
        return dict(type='ir.actions.act_window', name=_('Dock Appointments'), res_model=Booking._name, view_mode='list,form', domain=[('id', 'in', bookings.ids)])

    def write(self, vals):
        if 'state' in vals:
            self.check_access('write')
            # Completion/cancellation remain legal. Serialize their ordering with
            # confirmation so an old snapshot cannot reserve an already done transfer.
            self.env['gt.dock.door']._lock_warehouses(self.picking_type_id.warehouse_id)
        if {'company_id', 'picking_type_id'} & vals.keys():
            self.check_access('write')
            types = self.picking_type_id | self.env['stock.picking.type'].browse(vals.get('picking_type_id', []))
            self.env['gt.dock.door']._lock_warehouses(types.warehouse_id)
            links = self.env['gt.dock.booking.picking'].sudo().search([('picking_id', 'in', self.ids)])
            if links and any(('company_id' in vals and p.company_id.id != vals['company_id']) or ('picking_type_id' in vals and p.picking_type_id.id != vals['picking_type_id']) for p in self):
                raise ValidationError(_('A transfer with dock appointment history cannot change company or operation type.'))
        return super().write(vals)


class StockPickingType(models.Model):
    _inherit = 'stock.picking.type'

    def write(self, vals):
        if {'warehouse_id', 'company_id', 'code'} & vals.keys():
            self.check_access('write')
            warehouses = self.warehouse_id | self.env['stock.warehouse'].browse(vals.get('warehouse_id', []))
            self.env['gt.dock.door']._lock_warehouses(warehouses)
            if self.env['gt.dock.booking.picking'].sudo().search_count([('picking_id.picking_type_id', 'in', self.ids)]):
                if any(any(key in vals and (t[key].id if self._fields[key].type == 'many2one' else t[key]) != vals[key] for key in ('warehouse_id', 'company_id', 'code')) for t in self):
                    raise ValidationError(_('An operation type with dock appointment history cannot change its warehouse, company or operation code.'))
        return super().write(vals)
