from odoo import Command
from odoo.tests.common import TransactionCase, new_test_user


class DockCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company_a = cls.env['res.company'].create({'name': 'Dock Company A'})
        cls.company_b = cls.env['res.company'].create({'name': 'Dock Company B'})
        cls.env = cls.env(context=dict(cls.env.context, allowed_company_ids=[cls.company_a.id, cls.company_b.id]))
        Warehouse = cls.env['stock.warehouse']
        cls.a1 = Warehouse.create({'name': 'Warehouse A1', 'code': 'DA1', 'company_id': cls.company_a.id})
        cls.a2 = Warehouse.create({'name': 'Warehouse A2', 'code': 'DA2', 'company_id': cls.company_a.id})
        cls.b1 = Warehouse.create({'name': 'Warehouse B1', 'code': 'DB1', 'company_id': cls.company_b.id})
        cls.users = {}
        for role in ('scheduler', 'gate_operator', 'operator', 'manager'):
            cls.users[role] = new_test_user(cls.env, login='dock_' + role,
                groups='base.group_user,gt_warehouse_dock_booking.group_dock_' + role,
                context={'no_reset_password': True},
                company_id=cls.company_a.id, company_ids=[Command.set([cls.company_a.id, cls.company_b.id])])
        cls.users['unauthorized'] = new_test_user(cls.env, login='dock_unauthorized', groups='base.group_user',
            context={'no_reset_password': True},
            company_id=cls.company_a.id, company_ids=[Command.set([cls.company_a.id, cls.company_b.id])])
        cls.loading = cls.make_dock('LOAD', operation_type='loading')
        cls.unloading = cls.make_dock('UNLOAD', operation_type='unloading')
        cls.both = cls.make_dock('BOTH')
        cls.other = cls.make_dock('OTHER', warehouse=cls.b1)
        cls.schedule = cls.env['gt.dock.schedule'].create({'company_id': cls.company_a.id, 'warehouse_id': cls.a1.id, 'timezone': 'UTC'})

    @classmethod
    def make_dock(cls, code, warehouse=None, **extra):
        warehouse = warehouse or cls.a1
        values = dict(name=code, code=code, warehouse_id=warehouse.id, company_id=warehouse.company_id.id)
        values.update(extra)
        return cls.env['gt.dock.door'].create(values)

    def period(self, opening=8, closing=13, weekday='0', **extra):
        return self.env['gt.dock.schedule.line'].create(dict(schedule_id=self.schedule.id,
            weekday=weekday, opening_time=opening, closing_time=closing, **extra))

    def block_values(self, dock=None, start='2027-01-04 10:00:00', end='2027-01-04 12:00:00', **extra):
        dock = dock or self.both
        return dict(name='Maintenance', company_id=dock.company_id.id, warehouse_id=dock.warehouse_id.id,
                    dock_id=dock.id, start_datetime=start, end_datetime=end, reason='Scheduled maintenance', **extra)

    def as_user(self, records, role='manager', companies=None):
        return records.with_user(self.users[role]).with_context(allowed_company_ids=companies or [self.company_a.id])
