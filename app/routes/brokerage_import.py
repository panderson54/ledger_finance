"""
Brokerage import routes:
  GET  /brokerage-import
  POST /api/brokerage-import/preview      → one or more files; starts a background parse, returns job_id
  GET  /api/brokerage-import/preview/<id> → poll for the parse result
  POST /api/brokerage-import/commit       → {job_id, mapping, month}: writes the previewed accounts
"""
import logging
import threading

from flask import current_app, redirect, request, jsonify, url_for

from app.routes import main_bp
from app.routes.helpers import (
    _bad_request, _not_found, _get_app_setting, _get_anthropic_api_key, _parse_month_str,
)
from app.models import Account, Holding, HoldingAllocation, AccountSnapshot, ImportLog
from app import db
from app.brokerage_import import ImportJobStore, build_preview, commit_import, parse_upload
from app.brokerage_import.types import parsed_import_from_dict, parsed_import_to_dict

logger = logging.getLogger(__name__)

MAX_FILES_PER_IMPORT = 20

_MODELS = {
    'Account': Account, 'Holding': Holding, 'HoldingAllocation': HoldingAllocation,
    'AccountSnapshot': AccountSnapshot, 'ImportLog': ImportLog,
}


def _job_store() -> ImportJobStore:
    return ImportJobStore(current_app.config['IMPORT_JOB_DIR'])


def _valid_uploads():
    files = [f for f in request.files.getlist('files') + request.files.getlist('file') if f and f.filename]
    if not files:
        return None, _bad_request('At least one file is required')
    if len(files) > MAX_FILES_PER_IMPORT:
        return None, _bad_request(f'Upload at most {MAX_FILES_PER_IMPORT} files at a time')
    bad = [f.filename for f in files if not f.filename.lower().endswith(('.csv', '.pdf'))]
    if bad:
        return None, _bad_request(f'Only .csv or .pdf files are supported (not {", ".join(bad)})')
    return files, None


@main_bp.route('/brokerage-import')
def brokerage_import_page():
    return redirect(url_for('main.import_data') + '?tab=brokerage')


def _run_preview_job(app, store: ImportJobStore, job_id: str, files: list[tuple[str, bytes]]) -> None:
    with app.app_context():
        try:
            uploads = [(name, parse_upload(data, name)) for name, data in files]
            result = build_preview(db, _MODELS, uploads)
            store.update(job_id, status='done', result=result,
                         uploads=[[name, parsed_import_to_dict(p)] for name, p in uploads])
        except Exception as e:
            logger.warning('Brokerage import preview failed: job=%s files=%d error=%s', job_id, len(files), e)
            store.update(job_id, status='error', message=f'Could not process these files: {e}')


@main_bp.route('/api/brokerage-import/preview', methods=['POST'])
def api_brokerage_import_preview():
    """Parse in the background (slow PDFs on a Raspberry Pi outlast proxy timeouts); the client polls."""
    files, err = _valid_uploads()
    if err:
        return err

    store = _job_store()
    job_id = store.create()
    payload = [(f.filename, f.read()) for f in files]
    app = current_app._get_current_object()
    threading.Thread(target=_run_preview_job, args=(app, store, job_id, payload), daemon=True).start()
    return jsonify({'job_id': job_id, 'status': 'pending'})


@main_bp.route('/api/brokerage-import/preview/<job_id>', methods=['GET'])
def api_brokerage_import_preview_status(job_id):
    job = _job_store().get(job_id)
    if job is None:
        return jsonify({'status': 'not_found',
                        'error': 'This preview has expired or was already imported. Upload the files again.'}), 404
    if job['status'] == 'pending':
        return jsonify({'status': 'pending'})
    if job['status'] == 'error':
        return jsonify({'status': 'error', 'errors': [job['message']]})
    # Kept until commit: the commit reads the parsed statements from this job.
    return jsonify({'status': 'done', 'result': job['result']})


def _parse_mapping(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    mapping = {}
    for key, value in raw.items():
        if value in (None, ''):
            mapping[key] = None
            continue
        try:
            mapping[key] = int(value)
        except (TypeError, ValueError):
            return None
    return mapping


@main_bp.route('/api/brokerage-import/commit', methods=['POST'])
def api_brokerage_import_commit():
    """Write Holding + AccountSnapshot rows for every mapped account of a finished preview."""
    body = request.get_json(silent=True) or {}
    job_id = body.get('job_id')
    if not job_id:
        return _bad_request('job_id is required')
    month_date = _parse_month_str(body.get('month', ''))
    if month_date is None:
        return _bad_request('month is required (YYYY-MM)')
    mapping = _parse_mapping(body.get('mapping'))
    if mapping is None:
        return _bad_request('mapping must be an object of account key -> Ledger account id (or null)')

    store = _job_store()
    job = store.get(job_id)
    if job is None or job.get('status') != 'done':
        return _not_found('Import preview')
    uploads = [(name, parsed_import_from_dict(data)) for name, data in job['uploads']]

    ai_enabled = _get_app_setting('claude_classification_enabled', 'false') == 'true'
    api_key = _get_anthropic_api_key() if ai_enabled else ''

    try:
        result = commit_import(db, _MODELS, uploads, mapping, month_date, ai_enabled, api_key)
    except Exception as e:
        logger.warning('Brokerage import commit failed: job=%s error=%s', job_id, e)
        return jsonify({'success': False, 'errors': [f'Could not import: {e}'], 'error_type': 'server'}), 500

    if not result['success']:
        status = 500 if result.get('error_type') == 'server' else 400
        return jsonify(result), status
    store.delete(job_id)
    return jsonify(result)
