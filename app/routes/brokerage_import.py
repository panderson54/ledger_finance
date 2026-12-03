"""
Brokerage import routes:
  GET  /brokerage-import
  POST /api/brokerage-import/preview → one or more files; returns every detected account (no writes)
  POST /api/brokerage-import/commit  → the same files + mapping + month; writes the mapped accounts

Stateless: commit re-sends and re-parses the files (a few seconds) instead of the
server holding preview state between requests, so it works on any worker.
"""
import json
import logging

from flask import redirect, request, jsonify, url_for

from app.routes import main_bp
from app.routes.helpers import _bad_request, _get_app_setting, _get_anthropic_api_key, _parse_month_str
from app.models import Account, Holding, HoldingAllocation, AccountSnapshot, ImportLog
from app import db
from app.brokerage_import import build_preview, commit_import, parse_upload

logger = logging.getLogger(__name__)

MAX_FILES_PER_IMPORT = 20

_MODELS = {
    'Account': Account, 'Holding': Holding, 'HoldingAllocation': HoldingAllocation,
    'AccountSnapshot': AccountSnapshot, 'ImportLog': ImportLog,
}


def _parsed_uploads():
    """[(filename, ParsedImport)] in upload order (account keys depend on it), or an error response."""
    files = [f for f in request.files.getlist('files') + request.files.getlist('file') if f and f.filename]
    if not files:
        return None, _bad_request('At least one file is required')
    if len(files) > MAX_FILES_PER_IMPORT:
        return None, _bad_request(f'Upload at most {MAX_FILES_PER_IMPORT} files at a time')
    bad = [f.filename for f in files if not f.filename.lower().endswith(('.csv', '.pdf'))]
    if bad:
        return None, _bad_request(f'Only .csv or .pdf files are supported (not {", ".join(bad)})')
    return [(f.filename, parse_upload(f.read(), f.filename)) for f in files], None


def _parse_mapping(raw: str | None) -> dict | None:
    try:
        mapping_raw = json.loads(raw or '{}')
    except (ValueError, TypeError):
        return None
    if not isinstance(mapping_raw, dict):
        return None
    mapping = {}
    for key, value in mapping_raw.items():
        if value in (None, ''):
            mapping[key] = None
            continue
        try:
            mapping[key] = int(value)
        except (TypeError, ValueError):
            return None
    return mapping


@main_bp.route('/brokerage-import')
def brokerage_import_page():
    return redirect(url_for('main.import_data') + '?tab=brokerage')


@main_bp.route('/api/brokerage-import/preview', methods=['POST'])
def api_brokerage_import_preview():
    uploads, err = _parsed_uploads()
    if err:
        return err
    try:
        return jsonify(build_preview(db, _MODELS, uploads))
    except Exception as e:
        logger.warning('Brokerage import preview failed: files=%d error=%s', len(uploads), e)
        return jsonify({'error': f'Could not process these files: {e}'}), 500


@main_bp.route('/api/brokerage-import/commit', methods=['POST'])
def api_brokerage_import_commit():
    """Write Holding + AccountSnapshot rows for every mapped account in the uploaded files."""
    month_date = _parse_month_str(request.form.get('month', ''))
    if month_date is None:
        return _bad_request('month is required (YYYY-MM)')
    mapping = _parse_mapping(request.form.get('mapping'))
    if mapping is None:
        return _bad_request('mapping must be a JSON object of account key -> Ledger account id (or null)')
    uploads, err = _parsed_uploads()
    if err:
        return err

    ai_enabled = _get_app_setting('claude_classification_enabled', 'false') == 'true'
    api_key = _get_anthropic_api_key() if ai_enabled else ''

    try:
        result = commit_import(db, _MODELS, uploads, mapping, month_date, ai_enabled, api_key)
    except Exception as e:
        logger.warning('Brokerage import commit failed: files=%d error=%s', len(uploads), e)
        return jsonify({'success': False, 'errors': [f'Could not import: {e}'], 'error_type': 'server'}), 500

    if not result['success']:
        status = 500 if result.get('error_type') == 'server' else 400
        return jsonify(result), status
    return jsonify(result)
