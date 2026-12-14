"""Verify the staff report and database role against the initialized demo warehouse."""

import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import create_app
from support.analytics_eval import MAY
from support.warehouse import connect_warehouse

pytestmark = pytest.mark.skipif(not os.getenv('RETAIL_WAREHOUSE_DSN'), reason='Requires the demo pgvector warehouse.')


def test_reports_use_the_authenticated_staff_tenant(store, tmp_path, demo_password):
    app = create_app(store.path, tmp_path / 'checkpoints.sqlite')
    with TestClient(app, base_url='http://127.0.0.1') as client:
        for username, tenant, category, revisions in (
            ('agent', 'north', 'Peripherals', [1, 2]), ('south-supervisor', 'south', 'Audio', [1, 1]),
        ):
            assert client.post('/api/login', json={'username': username, 'password': demo_password}).is_success
            response = client.post('/api/analytics/returns', json={'question': MAY})
            assert response.status_code == 200, response.text
            report = response.json()
            assert report['tenant'] == tenant
            assert report['categories'][0]['category'] == category
            assert [source['revision'] for source in report['citations']] == revisions
            assert all(source['title'].startswith(tenant.title()) for source in report['citations'])


def test_reader_role_is_scoped_and_cannot_write():
    with connect_warehouse('RETAIL_WAREHOUSE_DSN') as db:
        assert db.execute('SELECT current_user AS role').fetchone()['role'] == 'retail_reader'
        assert not db.execute('SELECT tenant FROM retail.deliveries').fetchall()
        db.execute("SELECT set_config('retail.tenant', 'north', true)")
        for table in ('coverage', 'deliveries', 'policy_revision', 'policy_embedding'):
            # Table names are fixed by the test. There is no user-supplied SQL.
            assert db.execute(f'SELECT DISTINCT tenant FROM retail.{table}').fetchall() == [{'tenant': 'north'}]
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
            db.execute('UPDATE retail.deliveries SET category = category WHERE false')
