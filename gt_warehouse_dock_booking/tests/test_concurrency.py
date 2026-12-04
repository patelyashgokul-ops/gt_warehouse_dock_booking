import uuid

import psycopg2
from odoo import api, SUPERUSER_ID
from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger


@tagged('post_install', '-at_install')
class TestMaintenanceConcurrency(TransactionCase):
    """Overlapping transactions with distinct PostgreSQL backends and a stale snapshot."""
    @mute_logger('odoo.sql_db')
    def concurrent_blocks(self, conflicting):
        registry = self.env.registry
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            warehouse = env['stock.warehouse'].create({'name': 'Concurrent ' + uuid.uuid4().hex[:8], 'code': uuid.uuid4().hex[:5]})
            dock = env['gt.dock.door'].create({'name': 'Concurrent', 'code': 'CONCUR', 'warehouse_id': warehouse.id, 'company_id': warehouse.company_id.id})
            dock_id, warehouse_id, company_id = dock.id, warehouse.id, warehouse.company_id.id
            cr.commit()

        def values(second=False):
            return {'name': 'Concurrent maintenance', 'company_id': company_id, 'warehouse_id': warehouse_id,
                    'dock_id': dock_id, 'start_datetime': '2027-01-04 10:00:00' if not second or conflicting else '2027-01-04 12:00:00',
                    'end_datetime': '2027-01-04 12:00:00' if not second or conflicting else '2027-01-04 14:00:00', 'reason': 'Concurrency test'}

        try:
            with registry.cursor() as first, registry.cursor() as second:
                winner = api.Environment(first, SUPERUSER_ID, {'allowed_company_ids': [company_id]})
                contender = api.Environment(second, SUPERUSER_ID, {'allowed_company_ids': [company_id]})
                first.execute("SELECT pg_backend_pid(), current_setting('transaction_isolation')")
                first_pid, isolation = first.fetchone()
                second.execute('SELECT pg_backend_pid(), count(*) FROM gt_dock_block')
                second_pid, _ = second.fetchone()
                self.assertNotEqual(first_pid, second_pid)
                self.assertEqual(isolation, 'repeatable read')
                winner['gt.dock.block'].create(values())
                first.commit()
                with self.assertRaises(psycopg2.errors.SerializationFailure):
                    contender['gt.dock.block'].create(values(True))
                second.rollback()
            # Retry the entire transaction on a fresh snapshot, like Odoo retrying().
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [company_id]})
                if conflicting:
                    with self.assertRaises(ValidationError), cr.savepoint():
                        env['gt.dock.block'].create(values(True))
                else:
                    env['gt.dock.block'].create(values(True))
                cr.commit()
                cr.execute('SELECT count(*) FROM gt_dock_block WHERE dock_id=%s AND active', [dock_id])
                self.assertEqual(cr.fetchone()[0], 1 if conflicting else 2)
        finally:
            # Only disposable test fixtures commit. No business method commits.
            with registry.cursor() as cr:
                cr.execute('DELETE FROM gt_dock_block WHERE dock_id=%s', [dock_id])
                cr.execute('DELETE FROM gt_dock_door WHERE id=%s', [dock_id])
                cr.commit()

    def test_concurrent_conflicting_maintenance(self):
        self.concurrent_blocks(True)

    def test_concurrent_adjacent_maintenance(self):
        self.concurrent_blocks(False)
