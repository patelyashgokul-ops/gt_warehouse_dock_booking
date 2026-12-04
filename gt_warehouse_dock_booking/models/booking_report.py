from odoo import fields, models, tools


class BookingReport(models.Model):
    _name = 'gt.dock.booking.report'
    _description = 'Confirmed appointment analysis — current approved planned-start cohort'
    _auto = False
    _rec_name = 'booking_id'
    _order = 'planned_start desc'

    booking_id = fields.Many2one('gt.dock.booking', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    warehouse_id = fields.Many2one('stock.warehouse', readonly=True)
    dock_id = fields.Many2one('gt.dock.door', readonly=True)
    carrier_id = fields.Many2one('res.partner', readonly=True)
    responsible_user_id = fields.Many2one('res.users', readonly=True)
    operation_type = fields.Selection([('loading', 'Loading'), ('unloading', 'Unloading')], readonly=True)
    booking_type = fields.Selection([('scheduled', 'Scheduled'), ('walk_in', 'Walk-in')], readonly=True)
    state = fields.Selection([(s, s.replace('_', ' ').title()) for s in ('confirmed', 'arrived', 'in_progress', 'operation_completed', 'departed', 'cancelled', 'no_show')], readonly=True)
    planned_start = fields.Datetime(readonly=True)
    appointment_count = fields.Integer('Appointments', readonly=True, aggregator='sum')
    planned_minutes = fields.Float('Total Planned Minutes', readonly=True, aggregator='sum')
    waiting_minutes = fields.Float('Total Finalized Waiting Minutes', readonly=True, aggregator='sum')
    operation_minutes = fields.Float('Total Finalized Operation Minutes', readonly=True, aggregator='sum')
    turnaround_minutes = fields.Float('Total Finalized Turnaround Minutes', readonly=True, aggregator='sum')
    overrun_minutes = fields.Float('Total Finalized Overrun Minutes', readonly=True, aggregator='sum')
    waiting_samples = fields.Integer('Eligible Waiting Samples', readonly=True, aggregator='sum')
    operation_samples = fields.Integer('Eligible Operation Samples', readonly=True, aggregator='sum')
    turnaround_samples = fields.Integer('Eligible Turnaround Samples', readonly=True, aggregator='sum')

    def init(self):
        tools.drop_view_if_exists(self.env.cr, self._table)
        self.env.cr.execute('''CREATE VIEW gt_dock_booking_report AS
            SELECT id, id AS booking_id, company_id, warehouse_id, dock_id, carrier_id,
                responsible_user_id, operation_type, booking_type, state, planned_start,
                1 AS appointment_count,
                EXTRACT(EPOCH FROM planned_end - planned_start)/60 AS planned_minutes,
                CASE WHEN actual_operation_start >= actual_arrival THEN EXTRACT(EPOCH FROM actual_operation_start - actual_arrival)/60 END AS waiting_minutes,
                CASE WHEN actual_operation_end >= actual_operation_start THEN EXTRACT(EPOCH FROM actual_operation_end - actual_operation_start)/60 END AS operation_minutes,
                CASE WHEN actual_departure >= actual_arrival THEN EXTRACT(EPOCH FROM actual_departure - actual_arrival)/60 END AS turnaround_minutes,
                CASE WHEN actual_operation_end >= actual_operation_start THEN GREATEST(0, EXTRACT(EPOCH FROM actual_operation_end - planned_end)/60) END AS overrun_minutes,
                CASE WHEN actual_operation_start >= actual_arrival THEN 1 ELSE 0 END AS waiting_samples,
                CASE WHEN actual_operation_end >= actual_operation_start THEN 1 ELSE 0 END AS operation_samples,
                CASE WHEN actual_departure >= actual_arrival THEN 1 ELSE 0 END AS turnaround_samples
            FROM gt_dock_booking WHERE confirmation_datetime IS NOT NULL''')
