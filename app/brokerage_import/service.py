"""
DB-writing orchestration for brokerage import (CSV positions exports and PDF
statements, one or many files per import). Dependency-injection style (db,
models passed in), mirroring app/import_processor.py, so the parsing modules
stay pure/DB-free and this is the only place that touches the database for
this feature.

An "upload" is a (filename, ParsedImport) pair. Every account found in every
upload gets a key unique across the whole batch, so a Fidelity statement with
four accounts plus a Schwab and a Wealthfront statement yield six independent
rows for the user to map.
"""
import json
import logging
from collections import Counter
from datetime import datetime, timezone

from app.brokerage_import.parsing import parse_positions_csv
from app.brokerage_import.pdf_parsing import parse_positions_pdf
from app.brokerage_import.matching import suggest_matches
from app.brokerage_import.types import ParsedAccount, ParsedImport
from app.account_categories import INVESTMENT_CATS, CASH_CATS
from app.import_processor import _log_import

logger = logging.getLogger(__name__)

Upload = tuple[str, ParsedImport]


def parse_upload(file_bytes: bytes, filename: str) -> ParsedImport:
    lower = (filename or '').lower()
    if lower.endswith('.csv'):
        try:
            text = file_bytes.decode('utf-8-sig')
        except UnicodeDecodeError:
            result = ParsedImport(institution='unknown', source_format='csv')
            result.errors.append('This CSV file is not UTF-8 text.')
            return result
        return parse_positions_csv(text)
    if lower.endswith('.pdf'):
        return parse_positions_pdf(file_bytes)
    result = ParsedImport(institution='unknown', source_format='unknown')
    result.errors.append('Unsupported file type — upload a .csv or .pdf file.')
    return result


def _batch_accounts(uploads: list[Upload]) -> list[tuple[str, str, ParsedAccount]]:
    """[(batch-unique key, filename, account)] across every upload, in upload order."""
    return [
        (f'{i}|{acct.key}', filename, acct)
        for i, (filename, parsed) in enumerate(uploads)
        for acct in parsed.accounts
    ]


def _discrepancy(reported, computed) -> bool:
    if reported is None or computed is None or reported == 0:
        return False
    return abs(computed - reported) / abs(reported) > 0.01


def _default_month(uploads: list[Upload]) -> tuple[str, list[str]]:
    """Most common statement month (latest on a tie), plus a warning if the files disagree."""
    months = Counter(p.as_of_date.strftime('%Y-%m') for _, p in uploads if p.as_of_date and p.accounts)
    if not months:
        return datetime.today().strftime('%Y-%m'), []
    month = max(months, key=lambda m: (months[m], m))
    warnings = []
    if len(months) > 1:
        warnings.append(
            'These statements cover different months (' + ', '.join(sorted(months)) +
            '). Every mapped account is recorded under the one month you choose below.'
        )
    return month, warnings


def build_preview(db, models, uploads: list[Upload]) -> dict:
    """Read-only: suggest a Ledger account for every account in every upload. No DB writes."""
    Account = models['Account']
    batch = _batch_accounts(uploads)
    has_balance_only = any(acct.balance_only for _, _, acct in batch)
    allowed_cats = INVESTMENT_CATS | CASH_CATS if has_balance_only else INVESTMENT_CATS
    ledger_accounts = (
        Account.query.filter(Account.is_active == True, Account.category.in_(allowed_cats))
        .order_by(Account.name).all()
    )
    ledger_dicts = [
        {'id': a.id, 'name': a.name, 'institution': a.institution,
         'account_number': a.account_number, 'category': a.category}
        for a in ledger_accounts
    ]
    matches = suggest_matches([acct for _, _, acct in batch], ledger_dicts)

    accounts_out = []
    for (key, filename, acct), match in zip(batch, matches):
        accounts_out.append({
            'key': key,
            'filename': filename,
            'institution': acct.institution,
            'account_name': acct.account_name,
            'account_number_last4': acct.account_number_last4,
            'balance_only': acct.balance_only,
            'suggested_account_id': match['suggested_account_id'],
            'suggested_account_name': match['suggested_account_name'],
            'confidence': match['confidence'],
            'positions': [
                {'ticker': p.ticker, 'description': p.description, 'quantity': p.quantity,
                 'price': p.price, 'value': p.value}
                for p in acct.positions
            ],
            'cash_value': round(acct.cash_total, 2),
            'computed_total': acct.computed_total,
            'reported_total': acct.reported_total,
            'total_discrepancy_warning': _discrepancy(acct.reported_total, acct.computed_total),
        })

    default_month, warnings = _default_month(uploads)
    files_out = [
        {'filename': filename, 'institution': parsed.institution, 'source_format': parsed.source_format,
         'as_of_date': parsed.as_of_date.isoformat() if parsed.as_of_date else None,
         'account_count': len(parsed.accounts), 'warnings': parsed.warnings, 'errors': parsed.errors}
        for filename, parsed in uploads
    ]
    logger.info(
        'Brokerage import preview: files=%d accounts=%d institutions=%s',
        len(uploads), len(accounts_out), ','.join(sorted({p.institution for _, p in uploads})),
    )
    return {
        'files': files_out,
        'default_month': default_month,
        'accounts': accounts_out,
        'ledger_accounts': [{'id': a.id, 'name': a.name, 'category': a.category} for a in ledger_accounts],
        'warnings': warnings,
    }


def _validate_mapping(db, Account, batch, mapping: dict) -> tuple[list, list[str]]:
    validated, errors = [], []
    names_by_target: dict[int, list[str]] = {}
    for key, _, acct in batch:
        account_id = mapping.get(key)
        if account_id is None:
            continue  # user chose to skip this detected account
        account = db.session.get(Account, account_id)
        allowed = INVESTMENT_CATS | CASH_CATS if acct.balance_only else INVESTMENT_CATS
        if account is None or not account.is_active or account.category not in allowed:
            errors.append(f'Account id {account_id} is not a valid active investment account.')
            continue
        names_by_target.setdefault(account.id, []).append(acct.account_name)
        validated.append((account, acct))
    for account_id, names in names_by_target.items():
        if len(names) > 1:
            target = db.session.get(Account, account_id)
            errors.append(f'"{target.name}" is selected for more than one statement account '
                          f'({", ".join(names)}). Map each to a different Ledger account.')
    unknown = set(mapping) - {key for key, _, _ in batch}
    if unknown:
        errors.append('The files changed since they were analyzed. Click Analyze again, then Import.')
    return validated, errors


def _upsert_snapshot(AccountSnapshot, db, account_id: int, month_date, balance: float) -> None:
    snapshot = AccountSnapshot.query.filter_by(account_id=account_id, snapshot_date=month_date).first()
    if snapshot:
        snapshot.balance = balance
    else:
        db.session.add(AccountSnapshot(account_id=account_id, snapshot_date=month_date, balance=balance))


def commit_import(db, models, uploads: list[Upload], mapping: dict,
                  month_date, ai_enabled: bool, api_key: str) -> dict:
    """
    Write Holding/AccountSnapshot rows for every mapped account across all
    uploads, then recalculate metrics for month_date. All-or-nothing: a failure
    at any point rolls back the whole batch.
    """
    Account = models['Account']
    Holding = models['Holding']
    HoldingAllocation = models['HoldingAllocation']
    AccountSnapshot = models['AccountSnapshot']
    ImportLog = models['ImportLog']

    warnings = [w for _, parsed in uploads for w in parsed.warnings]
    batch = _batch_accounts(uploads)
    validated, errors = _validate_mapping(db, Account, batch, mapping)
    if errors:
        return {'success': False, 'errors': errors, 'warnings': warnings, 'error_type': 'validation'}
    if not validated:
        return {'success': False, 'errors': ['No accounts were mapped for import.'],
                'warnings': warnings, 'error_type': 'validation'}

    holdings_created = holdings_updated = holdings_archived = 0
    classified = classification_skipped = 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    try:
        for account, parsed_account in validated:
            if parsed_account.balance_only:
                _upsert_snapshot(AccountSnapshot, db, account.id, month_date, parsed_account.computed_total)
                continue

            existing_holdings = {
                h.ticker.upper(): h for h in Holding.query.filter_by(account_id=account.id).all()
            }
            seen_tickers = set()

            for pos in parsed_account.positions:
                seen_tickers.add(pos.ticker)
                holding = existing_holdings.get(pos.ticker)
                is_new = holding is None
                if is_new:
                    holding = Holding(account_id=account.id, ticker=pos.ticker)
                    db.session.add(holding)
                holding.is_active = True
                holding.shares = pos.quantity
                holding.name = (pos.description or pos.ticker)[:100]
                if pos.price is not None:
                    holding.last_price = pos.price
                    holding.last_fetched = now

                if not is_new:
                    holdings_updated += 1
                    continue
                holdings_created += 1
                db.session.flush()  # populate holding.id for allocation rows
                if not (ai_enabled and api_key):
                    classification_skipped += 1
                    continue
                try:
                    from app.classification_service import get_or_classify
                    cls_result, _ = get_or_classify(pos.ticker, api_key)
                    holding.cap_class = cls_result.get('market_cap_tilt')
                    for asset_cls, pct in cls_result.get('sector_weights', {}).items():
                        if pct > 0:
                            db.session.add(HoldingAllocation(
                                holding_id=holding.id, asset_class=asset_cls, percentage=pct,
                            ))
                    classified += 1
                except Exception as e:
                    logger.warning('Classification failed: ticker=%s error=%s', pos.ticker, e)
                    warnings.append(f'Could not classify new ticker {pos.ticker}: {e}')
                    classification_skipped += 1

            for ticker, holding in existing_holdings.items():
                if ticker not in seen_tickers and holding.is_active:
                    holding.is_active = False
                    holdings_archived += 1

            _upsert_snapshot(AccountSnapshot, db, account.id, month_date, parsed_account.computed_total)

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning('Brokerage import commit failed: files=%d error=%s', len(uploads), e)
        return {'success': False, 'errors': [f'Database error during import: {e}'],
                'warnings': warnings, 'error_type': 'server'}

    from app.metrics_service import recalculate_metrics
    recalculate_metrics(month_date)

    filenames = ', '.join(filename for filename, _ in uploads)
    total_records = holdings_created + holdings_updated + holdings_archived + len(validated)
    _log_import(
        db, ImportLog, filenames[:255], total_records, 'success' if not warnings else 'partial', None,
        json.dumps({
            'source_formats': sorted({p.source_format for _, p in uploads}),
            'institutions': sorted({p.institution for _, p in uploads}),
            'files': len(uploads), 'accounts': len(validated), 'holdings_created': holdings_created,
            'holdings_updated': holdings_updated, 'holdings_archived': holdings_archived,
        }),
    )
    logger.info(
        'Brokerage import committed: files=%d accounts=%d created=%d updated=%d archived=%d classified=%d',
        len(uploads), len(validated), holdings_created, holdings_updated, holdings_archived, classified,
    )

    return {
        'success': True,
        'month': month_date.strftime('%Y-%m'),
        'accounts_updated': len(validated),
        'holdings_created': holdings_created,
        'holdings_updated': holdings_updated,
        'holdings_archived': holdings_archived,
        'snapshots_upserted': len(validated),
        'classified': classified,
        'classification_skipped': classification_skipped,
        'warnings': warnings,
        'errors': [],
    }
