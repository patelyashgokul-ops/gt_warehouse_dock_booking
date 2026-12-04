from odoo import api, fields, models
from odoo.exceptions import ValidationError


class DockReportWizard(models.TransientModel):
    _name = 'gt.dock.report.wizard'
    _description = 'Print Warehouse Dock Operational Report'

    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    warehouse_ids = fields.Many2many('stock.warehouse')
    dock_ids = fields.Many2many('gt.dock.door')
    date_from = fields.Date(required=True, default=fields.Date.context_today)
    date_to = fields.Date(required=True, default=fields.Date.context_today)
    preset = fields.Selection([(s,s.replace('_',' ').title()) for s in ('today','yesterday','this_week','last_week','this_month','last_month','last_30_days','custom')], required=True, default='custom')
    operation_type = fields.Selection([('loading', 'Loading'), ('unloading', 'Unloading')])
    booking_type = fields.Selection([('scheduled', 'Scheduled'), ('walk_in', 'Walk-in')])
    state = fields.Selection([(s,s.replace('_',' ').title()) for s in ('confirmed','arrived','in_progress','operation_completed','departed','cancelled','no_show')])
    carrier_id = fields.Many2one('res.partner')
    responsible_user_id = fields.Many2one('res.users')
    include_detail = fields.Boolean(default=True)
    report_type = fields.Selection([('operations', 'Daily Dock Operations'), ('utilization', 'Dock Utilization'),
                                    ('timing', 'Vehicle Waiting & Turnaround'), ('all', 'Consolidated Operational Report')], required=True, default='all')

    def _filters(self):
        self.ensure_one()
        self.env['gt.dock.dashboard']._authorize()
        self.check_access('read')
        if self.report_type not in ('operations', 'utilization', 'timing', 'all'):
            raise ValidationError('Invalid report type.')
        return dict(company_id=self.company_id.id, warehouse_ids=self.warehouse_ids.ids, dock_ids=self.dock_ids.ids,
            preset=self.preset, date_from=str(self.date_from), date_to=str(self.date_to), operation_type=self.operation_type, state=self.state,
            booking_type=self.booking_type, carrier_id=self.carrier_id.id, responsible_user_id=self.responsible_user_id.id)

    def action_print(self):
        filters = self._filters()
        self.env['gt.dock.dashboard']._scope(filters, fields.Datetime.now())
        return self.env.ref('gt_warehouse_dock_booking.action_operational_report').report_action(self)


class OperationalReport(models.AbstractModel):
    _name = 'report.gt_warehouse_dock_booking.operational_report'
    _description = 'Protected Warehouse Dock PDF renderer'

    @api.model
    def _get_report_values(self, docids, data=None):
        self.env['gt.dock.dashboard']._authorize()
        if not isinstance(docids, list) or len(docids) != 1 or type(docids[0]) is not int:
            raise ValidationError('Print one authorized report wizard at a time.')
        wizard = self.env['gt.dock.report.wizard'].browse(docids).exists()
        if not wizard:
            raise ValidationError('Report wizard has expired. Open a new report.')
        # Client data is deliberately ignored; recompute from the protected wizard.
        result = self.env['gt.dock.dashboard'].get_dashboard(wizard._filters())
        return dict(doc_ids=docids, doc_model=wizard._name, docs=wizard, report=result,
                    company=wizard.company_id, fmt=lambda v: 'N/A' if v is None else f'{v:,.2f}' if isinstance(v, (int, float)) else v)
