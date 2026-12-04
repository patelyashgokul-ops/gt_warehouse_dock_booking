import threading
import uuid

import psycopg2
from odoo import api, SUPERUSER_ID
from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged('post_install', '-at_install')
class TestMaintenanceConcurrency(TransactionCase):
    """Committed fixtures and independent transactions, including a stale snapshot.

    No business code commits. These commits are confined to an isolated test DB.
    """
    def concurrent_blocks(self, conflicting):
        registry = self.env.registry
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            warehouse = env['stock.warehouse'].create({'name': 'Concurrent ' + uuid.uuid4().hex[:8], 'code': uuid.uuid4().hex[:5]})
            dock = env['gt.dock.door'].create({'name': 'Concurrent', 'code': 'CONCUR', 'warehouse_id': warehouse.id, 'company_id': warehouse.company_id.id})
            dock_id, warehouse_id, company_id = dock.id, warehouse.id, warehouse.company_id.id
            cr.commit()
        snapshot_ready = threading.Event()
        attempt_ready = threading.Event()
        results = []
        def values(second=False):
            return {'name': 'Concurrent maintenance', 'company_id': company_id, 'warehouse_id': warehouse_id,
                    'dock_id': dock_id, 'start_datetime': '2027-01-04 10:00:00' if not second or conflicting else '2027-01-04 12:00:00',
                    'end_datetime': '2027-01-04 12:00:00' if not second or conflicting else '2027-01-04 14:00:00', 'reason': 'Concurrency test'}
        def contender():
            try:
                with registry.cursor() as cr:
                    env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [company_id]})
                    cr.execute('SELECT count(*) FROM gt_dock_block')  # establish repeatable-read snapshot
                    snapshot_ready.set()
                    if not attempt_ready.wait(15):
                        raise RuntimeError('First transaction did not reach create')
                    try:
                        env['gt.dock.block'].create(values(True))
                        cr.commit()
                        results.append('unexpected stale commit')
                    except psycopg2.errors.SerializationFailure:
                        cr.rollback()
                        results.append('serialization rejected')
                # Retry with a fresh snapshot, just as Odoo retrying() does.
                with registry.cursor() as cr:
                    env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [company_id]})
                    try:
                        env['gt.dock.block'].create(values(True))
                        cr.commit()
                        results.append('retry accepted')
                    except ValidationError:
                        cr.rollback()
                        results.append('overlap rejected')
            except Exception as exc:
                results.append(repr(exc))
                snapshot_ready.set()
        thread = threading.Thread(target=contender, daemon=True)
        try:
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [company_id]})
                env['gt.dock.block'].create(values())
                thread.start()
                self.assertTrue(snapshot_ready.wait(15))
                attempt_ready.set()
                cr.commit()
            thread.join(20)
            self.assertFalse(thread.is_alive(), 'Concurrent transaction did not finish')
            self.assertEqual(results, ['serialization rejected', 'overlap rejected' if conflicting else 'retry accepted'])
            with registry.cursor() as cr:
                cr.execute('SELECT count(*) FROM gt_dock_block WHERE dock_id=%s AND active', [dock_id])
                self.assertEqual(cr.fetchone()[0], 1 if conflicting else 2)
        finally:
            # Keep standard warehouse fixture in the disposable database; remove addon records.
            thread.join(20) if thread.ident else None
            with registry.cursor() as cr:
                cr.execute('DELETE FROM gt_dock_block WHERE dock_id=%s', [dock_id])
                cr.execute('DELETE FROM gt_dock_door WHERE id=%s', [dock_id])
                cr.commit()

    def test_concurrent_conflicting_maintenance(self):
        self.concurrent_blocks(True)

    def test_concurrent_adjacent_maintenance(self):
        self.concurrent_blocks(False)
