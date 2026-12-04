import uuid

import psycopg2
from odoo import api, SUPERUSER_ID
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger


@tagged('post_install', '-at_install')
class TestCapacityConcurrency(TransactionCase):
    @mute_logger('odoo.sql_db')
    def race(self, kind):
        registry=self.env.registry
        with registry.cursor() as cr:
            env=api.Environment(cr,SUPERUSER_ID,{})
            wh=env['stock.warehouse'].create(dict(name='Capacity race '+uuid.uuid4().hex[:6],code=uuid.uuid4().hex[:5]))
            dock=env['gt.dock.door'].create(dict(name='Race',code='RACE',warehouse_id=wh.id,company_id=wh.company_id.id))
            schedule=env['gt.dock.schedule'].create(dict(warehouse_id=wh.id,company_id=wh.company_id.id,timezone='UTC'))
            block=env['gt.dock.block'].create(dict(name='Race block',warehouse_id=wh.id,company_id=wh.company_id.id,dock_id=dock.id,
                start_datetime='2027-01-04 10:00:00',end_datetime='2027-01-04 11:00:00',reason='Maintenance race'))
            wh_id,dock_id,schedule_id,block_id,company_id=wh.id,dock.id,schedule.id,block.id,wh.company_id.id
            cr.commit()
        model,identity,first_value,second_value={
            'schedule':('gt.dock.schedule',schedule_id,{'timezone':'Asia/Kolkata'},{'timezone':'Europe/London'}),
            'activation':('gt.dock.door',dock_id,{'active':False},{'active':True}),
            'maintenance':('gt.dock.block',block_id,{'active':False},{'active':True}),
        }[kind]
        try:
            with registry.cursor() as first,registry.cursor() as second:
                a=api.Environment(first,SUPERUSER_ID,{'allowed_company_ids':[company_id]})
                b=api.Environment(second,SUPERUSER_ID,{'allowed_company_ids':[company_id]})
                first.execute('SELECT pg_backend_pid()'); pid=first.fetchone()[0]
                second.execute('SELECT pg_backend_pid()'); self.assertNotEqual(pid,second.fetchone()[0])
                old=b['gt.dock.capacity.revision'].search([('warehouse_id','=',wh_id)])
                old_count=len(old)
                a[model].browse(identity).write(first_value)
                first.commit()
                # A reporting reader keeps a consistent old snapshot, without blocking the writer.
                self.assertEqual(b['gt.dock.capacity.revision'].search_count([('warehouse_id','=',wh_id)]),old_count)
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    b[model].browse(identity).write(second_value)
                second.rollback()
            with registry.cursor() as cr:
                env=api.Environment(cr,SUPERUSER_ID,{'allowed_company_ids':[company_id]})
                env[model].browse(identity).write(second_value)
                rows=env['gt.dock.capacity.revision'].search([('warehouse_id','=',wh_id)],order='effective_at')
                self.assertEqual(len(rows),old_count+2)
                self.assertEqual(len(set(rows.mapped('effective_at'))),len(rows))
                self.assertEqual(rows.mapped('effective_at'),sorted(rows.mapped('effective_at')))
                cr.commit()
        finally:
            with registry.cursor() as cr:
                # Explicit cleanup of committed disposable fixtures, never production workflows.
                cr.execute('DELETE FROM gt_dock_capacity_revision WHERE warehouse_id=%s',[wh_id])
                cr.execute('DELETE FROM gt_dock_block WHERE id=%s',[block_id])
                cr.execute('DELETE FROM gt_dock_schedule WHERE id=%s',[schedule_id])
                cr.execute('DELETE FROM gt_dock_door WHERE id=%s',[dock_id])
                cr.commit()

    def test_concurrent_schedule_revisions_and_readers(self): self.race('schedule')
    def test_concurrent_activation_revisions_and_readers(self): self.race('activation')
    def test_concurrent_maintenance_revisions_and_readers(self): self.race('maintenance')

    def test_multiple_changes_and_transaction_rollback(self):
        wh=self.env['stock.warehouse'].create(dict(name='Rollback '+uuid.uuid4().hex[:6],code=uuid.uuid4().hex[:5]))
        dock=self.env['gt.dock.door'].create(dict(name='Rollback',code='ROLL',warehouse_id=wh.id,company_id=wh.company_id.id))
        History=self.env['gt.dock.capacity.revision']
        count=History.search_count([('warehouse_id','=',wh.id)])
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with self.env.cr.savepoint():
                dock.write({'active':False})
                dock.write({'active':True})
                self.assertEqual(History.search_count([('warehouse_id','=',wh.id)]),count+2)
                raise RuntimeError('rollback')
        self.assertEqual(History.search_count([('warehouse_id','=',wh.id)]),count)
        self.assertTrue(dock.active)
