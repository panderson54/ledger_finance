"""Unit tests for the brokerage-import job store, ParsedImport serialization and upload parsing."""
import os
import time
from datetime import date

import pytest

from app.brokerage_import import ImportJobStore, parse_upload
from app.brokerage_import import job_store as job_store_module
from app.brokerage_import.types import (
    ParsedAccount, ParsedImport, ParsedPosition, parsed_import_from_dict, parsed_import_to_dict,
)


@pytest.fixture
def store(tmp_path):
    return ImportJobStore(str(tmp_path / 'jobs'))


class TestImportJobStore:
    def test_create_update_get_delete(self, store):
        job_id = store.create()
        assert store.get(job_id)['status'] == 'pending'
        store.update(job_id, status='done', result={'accounts': []})
        assert store.get(job_id)['result'] == {'accounts': []}
        store.delete(job_id)
        assert store.get(job_id) is None

    def test_visible_to_a_second_store_on_the_same_directory(self, store):
        job_id = store.create()
        store.update(job_id, status='done')
        assert ImportJobStore(store.directory).get(job_id)['status'] == 'done'

    def test_rejects_ids_that_are_not_ours(self, store):
        for bad in ('../../etc/passwd', 'abc', '', None, 'G' * 32):
            assert store.get(bad) is None
        store.delete('../../etc/passwd')  # no-op, no error

    def test_missing_directory_and_unknown_job(self, store):
        assert store.get('0' * 32) is None
        store.prune()

    def test_update_of_vanished_job_raises(self, store):
        with pytest.raises(KeyError):
            store.update('0' * 32, status='done')

    def test_expired_job_is_gone(self, store, monkeypatch):
        job_id = store.create()
        later = time.time() + job_store_module.JOB_TTL_SECONDS + 1
        monkeypatch.setattr(job_store_module.time, 'time', lambda: later)
        assert store.get(job_id) is None
        assert not os.path.exists(os.path.join(store.directory, f'{job_id}.json'))

    def test_prune_removes_stale_files_only(self, store):
        old_id, fresh_id = store.create(), store.create()
        old_path = os.path.join(store.directory, f'{old_id}.json')
        stale = time.time() - job_store_module.JOB_TTL_SECONDS - 10
        os.utime(old_path, (stale, stale))
        store.prune()
        assert not os.path.exists(old_path)
        assert store.get(fresh_id) is not None


class TestParsedImportSerialization:
    def test_round_trip(self):
        parsed = ParsedImport(
            institution='fidelity', source_format='pdf', as_of_date=date(2026, 9, 30),
            accounts=[ParsedAccount(
                key='fidelity:IRA:1234', institution='fidelity', account_name='IRA',
                account_number_last4='1234', cash_total=1.5, reported_total=None, computed_total=11.5,
                positions=[ParsedPosition(ticker='VTI', description='Vanguard', quantity=1.0,
                                          price=10.0, value=10.0)],
            )],
            warnings=['w'], errors=[],
        )
        assert parsed_import_from_dict(parsed_import_to_dict(parsed)) == parsed

    def test_round_trip_without_date_or_accounts(self):
        parsed = ParsedImport(institution='unknown', source_format='csv', errors=['bad'])
        assert parsed_import_from_dict(parsed_import_to_dict(parsed)) == parsed


class TestParseUpload:
    def test_csv(self):
        csv = b'Account Name,Account Number,Symbol,Quantity,Current Value\nIRA,X1234,VTI,1,10\n'
        assert parse_upload(csv, 'positions.CSV').accounts[0].positions[0].ticker == 'VTI'

    def test_non_utf8_csv_is_an_error(self):
        assert parse_upload(b'\xff\xfe\x00bad', 'positions.csv').errors

    def test_unsupported_extension(self):
        assert parse_upload(b'hello', 'notes.txt').errors

    def test_unreadable_pdf_is_an_error_not_an_exception(self):
        assert parse_upload(b'not a pdf', 'statement.pdf').errors
