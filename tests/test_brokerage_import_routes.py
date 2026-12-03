"""
Route-level tests for:
  GET  /brokerage-import
  POST /api/brokerage-import/preview      (one or more files; starts background job, returns job_id)
  GET  /api/brokerage-import/preview/<id> (poll for result)
  POST /api/brokerage-import/commit       ({job_id, mapping, month})
"""
import io
import time
from unittest.mock import patch

from app.brokerage_import import ImportJobStore
from app.models import Holding, AccountSnapshot, CalculatedMetric, ImportLog
from app import db as _db

from tests.conftest import make_investment_account, make_holding


FIDELITY_CSV = (
    "Account Name,Account Number,Symbol,Description,Quantity,Last Price,Current Value\n"
    "Individual,X12345678,VTI,VANGUARD TOTAL STOCK MKT ETF,10.5,280.11,2941.16\n"
    "Individual,X12345678,SPAXX,FIDELITY GOVERNMENT MONEY MARKET,150.0,1.00,150.00\n"
).encode('utf-8')

FIDELITY_IRA_CSV = (
    "Account Name,Account Number,Symbol,Description,Quantity,Last Price,Current Value\n"
    "Rollover IRA,X99994321,FXAIX,FIDELITY 500 INDEX FUND,20,200.00,4000.00\n"
).encode('utf-8')


def _post_files(client, files):
    data = {'files': [(io.BytesIO(content), name) for content, name in files]}
    return client.post('/api/brokerage-import/preview', data=data, content_type='multipart/form-data')


def _wait(client, job_id):
    for _ in range(50):  # up to 5 seconds
        status = client.get(f'/api/brokerage-import/preview/{job_id}').get_json()
        if status['status'] != 'pending':
            return status
        time.sleep(0.1)
    raise TimeoutError('Preview job did not complete in time')


def _preview(client, files=((FIDELITY_CSV, 'positions.csv'),)):
    """POST the files, poll until done; returns (job_id, final poll body)."""
    r = _post_files(client, files)
    assert r.status_code == 200
    job_id = r.get_json()['job_id']
    return job_id, _wait(client, job_id)


def _commit(client, job_id, mapping, month='2026-07'):
    return client.post('/api/brokerage-import/commit', json={'job_id': job_id, 'mapping': mapping, 'month': month})


def _previewed(client, files=((FIDELITY_CSV, 'positions.csv'),)):
    """(job_id, [account keys]) for a finished preview."""
    job_id, status = _preview(client, files)
    return job_id, [a['key'] for a in status['result']['accounts']]


class TestBrokerageImportPage:
    def test_page_redirects_to_import_tab(self, client, db):
        r = client.get('/brokerage-import')
        assert r.status_code == 302
        assert '/import' in r.headers['Location']
        assert 'tab=brokerage' in r.headers['Location']


class TestPreview:
    def test_no_file_returns_400(self, client, db):
        r = client.post('/api/brokerage-import/preview')
        assert r.status_code == 400

    def test_unsupported_extension_returns_400(self, client, db):
        r = _post_files(client, [(FIDELITY_CSV, 'positions.csv'), (b'hello', 'notes.txt')])
        assert r.status_code == 400
        assert 'notes.txt' in r.get_json()['error']

    def test_too_many_files_returns_400(self, client, db):
        r = _post_files(client, [(FIDELITY_CSV, f'p{i}.csv') for i in range(21)])
        assert r.status_code == 400

    def test_single_file_field_still_accepted(self, client, db):
        r = client.post('/api/brokerage-import/preview', content_type='multipart/form-data',
                        data={'file': (io.BytesIO(FIDELITY_CSV), 'positions.csv')})
        assert r.status_code == 200
        assert _wait(client, r.get_json()['job_id'])['status'] == 'done'

    def test_post_returns_job_id_immediately(self, client, db):
        r = _post_files(client, [(FIDELITY_CSV, 'positions.csv')])
        assert r.status_code == 200
        body = r.get_json()
        assert body['job_id']
        assert body['status'] == 'pending'

    def test_poll_unknown_job_returns_404(self, client, db):
        assert client.get('/api/brokerage-import/preview/' + '0' * 32).status_code == 404

    def test_poll_malformed_job_id_returns_404(self, client, db):
        assert client.get('/api/brokerage-import/preview/..%2F..%2Fsecret').status_code == 404

    def test_job_state_is_on_disk_for_other_workers(self, client, db, app):
        # The bug behind "could not check processing status": polls landing on another
        # worker process found nothing. Any store over the same directory must see the job.
        job_id, _ = _preview(client)
        other_worker = ImportJobStore(app.config['IMPORT_JOB_DIR'])
        assert other_worker.get(job_id)['status'] == 'done'

    def test_valid_csv_parses_to_expected_shape(self, client, db):
        _, status = _preview(client)
        assert status['status'] == 'done'
        body = status['result']
        assert body['files'][0]['institution'] == 'fidelity'
        assert len(body['accounts']) == 1
        assert {p['ticker'] for p in body['accounts'][0]['positions']} == {'VTI'}
        assert body['accounts'][0]['filename'] == 'positions.csv'

    def test_multiple_files_each_account_gets_its_own_row(self, client, db):
        _, status = _preview(client, [(FIDELITY_CSV, 'individual.csv'), (FIDELITY_IRA_CSV, 'ira.csv')])
        accounts = status['result']['accounts']
        assert [a['account_name'] for a in accounts] == ['Individual', 'Rollover IRA']
        assert len({a['key'] for a in accounts}) == 2
        assert len(status['result']['files']) == 2

    def test_unparseable_file_reports_error_per_file(self, client, db):
        _, status = _preview(client, [(b'not,a,recognizable,export\nfoo,bar,baz,qux', 'junk.csv'),
                                      (FIDELITY_CSV, 'positions.csv')])
        files = status['result']['files']
        assert files[0]['errors']
        assert not files[1]['errors']
        assert len(status['result']['accounts']) == 1

    def test_parse_crash_reports_error_status(self, client, db):
        with patch('app.routes.brokerage_import.parse_upload', side_effect=RuntimeError('boom')):
            _, status = _preview(client)
        assert status['status'] == 'error'
        assert 'boom' in status['errors'][0]

    def test_preview_does_not_write_holdings(self, client, db):
        make_investment_account(db.session, name='Fidelity Brokerage')
        _preview(client)
        assert Holding.query.count() == 0


class TestCommit:
    def test_missing_job_id_returns_400(self, client, db):
        r = client.post('/api/brokerage-import/commit', json={'mapping': {}, 'month': '2026-07'})
        assert r.status_code == 400

    def test_missing_month_returns_400(self, client, db):
        job_id, _ = _previewed(client)
        r = client.post('/api/brokerage-import/commit', json={'job_id': job_id, 'mapping': {}})
        assert r.status_code == 400

    def test_malformed_mapping_returns_400(self, client, db):
        job_id, keys = _previewed(client)
        assert _commit(client, job_id, 'not-a-dict').status_code == 400
        assert _commit(client, job_id, {keys[0]: 'abc'}).status_code == 400

    def test_unknown_job_returns_404(self, client, db):
        assert _commit(client, '0' * 32, {}).status_code == 404

    def test_mapping_references_nonexistent_account_returns_400(self, client, db):
        job_id, keys = _previewed(client)
        assert _commit(client, job_id, {keys[0]: 99999}).status_code == 400

    def test_mapping_references_non_investment_account_returns_400(self, client, db):
        cash_acct = make_investment_account(db.session, name='Checking')
        cash_acct.category = 'checking'
        _db.session.commit()
        job_id, keys = _previewed(client)
        assert _commit(client, job_id, {keys[0]: cash_acct.id}).status_code == 400

    def test_mapping_key_not_in_preview_returns_400(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client)
        assert _commit(client, job_id, {keys[0]: acct.id, '9|bogus': None}).status_code == 400

    def test_same_ledger_account_for_two_statement_accounts_returns_400(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client, [(FIDELITY_CSV, 'a.csv'), (FIDELITY_IRA_CSV, 'b.csv')])
        r = _commit(client, job_id, {keys[0]: acct.id, keys[1]: acct.id})
        assert r.status_code == 400
        assert 'more than one' in r.get_json()['errors'][0]
        assert Holding.query.count() == 0

    def test_full_success_creates_holdings_and_snapshot(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client)
        r = _commit(client, job_id, {keys[0]: acct.id})
        assert r.status_code == 200
        body = r.get_json()
        assert body['success'] is True
        assert body['holdings_created'] == 1  # VTI (SPAXX folds into cash)
        assert body['snapshots_upserted'] == 1

        holding = Holding.query.filter_by(account_id=acct.id, ticker='VTI').first()
        assert float(holding.shares) == 10.5
        snapshot = AccountSnapshot.query.filter_by(account_id=acct.id).first()
        assert float(snapshot.balance) == 3091.16  # 2941.16 + 150.00 cash

    def test_multi_file_commit_updates_every_mapped_account(self, client, db):
        brokerage = make_investment_account(db.session, name='Fidelity Brokerage')
        ira = make_investment_account(db.session, name='Fidelity IRA')
        job_id, keys = _previewed(client, [(FIDELITY_CSV, 'a.csv'), (FIDELITY_IRA_CSV, 'b.csv')])
        r = _commit(client, job_id, {keys[0]: brokerage.id, keys[1]: ira.id})
        assert r.status_code == 200
        assert r.get_json()['accounts_updated'] == 2
        assert Holding.query.filter_by(account_id=brokerage.id, ticker='VTI').count() == 1
        assert Holding.query.filter_by(account_id=ira.id, ticker='FXAIX').count() == 1
        assert float(AccountSnapshot.query.filter_by(account_id=ira.id).first().balance) == 4000.0

    def test_skipped_statement_account_is_not_written(self, client, db):
        ira = make_investment_account(db.session, name='Fidelity IRA')
        job_id, keys = _previewed(client, [(FIDELITY_CSV, 'a.csv'), (FIDELITY_IRA_CSV, 'b.csv')])
        r = _commit(client, job_id, {keys[0]: None, keys[1]: ira.id})
        assert r.status_code == 200
        assert {h.ticker for h in Holding.query.all()} == {'FXAIX'}

    def test_preview_is_consumed_by_successful_commit(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client)
        assert _commit(client, job_id, {keys[0]: acct.id}).status_code == 200
        assert _commit(client, job_id, {keys[0]: acct.id}).status_code == 404

    def test_full_success_triggers_metrics_recalculation(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client)
        _commit(client, job_id, {keys[0]: acct.id})
        metric = CalculatedMetric.query.filter_by(metric_date=__import__('datetime').date(2026, 7, 1)).first()
        assert metric is not None
        assert metric.total_assets is not None

    def test_full_success_writes_import_log(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client)
        _commit(client, job_id, {keys[0]: acct.id})
        log = ImportLog.query.order_by(ImportLog.id.desc()).first()
        assert log.status in ('success', 'partial')
        assert log.file_name == 'positions.csv'

    def test_reactivates_previously_archived_ticker_not_duplicated(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        holding = make_holding(db.session, acct.id, ticker='VTI', shares=1, price=100)
        holding.is_active = False
        _db.session.commit()

        job_id, keys = _previewed(client)
        _commit(client, job_id, {keys[0]: acct.id})

        holdings = Holding.query.filter_by(account_id=acct.id, ticker='VTI').all()
        assert len(holdings) == 1
        assert holdings[0].is_active is True
        assert float(holdings[0].shares) == 10.5

    def test_active_holding_absent_from_file_gets_archived(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        stale_holding = make_holding(db.session, acct.id, ticker='OLDFUND', shares=5, price=10)

        job_id, keys = _previewed(client)
        _commit(client, job_id, {keys[0]: acct.id})

        _db.session.refresh(stale_holding)
        assert stale_holding.is_active is False

    def test_ai_disabled_still_creates_holding_without_classification(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client)
        body = _commit(client, job_id, {keys[0]: acct.id}).get_json()
        assert body['success'] is True
        assert body['classified'] == 0
        assert body['classification_skipped'] == 1
        assert Holding.query.filter_by(account_id=acct.id, ticker='VTI').first() is not None

    def test_nothing_mapped_returns_400(self, client, db):
        make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client)
        assert _commit(client, job_id, {keys[0]: None}).status_code == 400

    def test_db_failure_rolls_back_returns_500_and_keeps_preview(self, client, db):
        acct = make_investment_account(db.session, name='Fidelity Brokerage')
        job_id, keys = _previewed(client)
        with patch.object(_db.session, 'commit', side_effect=Exception('boom')):
            r = _commit(client, job_id, {keys[0]: acct.id})
        assert r.status_code == 500
        assert Holding.query.count() == 0
        assert _commit(client, job_id, {keys[0]: acct.id}).status_code == 200  # retry works
