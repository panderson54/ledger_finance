"""
Pure account-matching logic: map parsed institutional accounts to existing
Ledger accounts. Operates on plain dicts (not ORM instances) so it stays
DB-free and unit-testable; callers convert Account rows to dicts first.
"""
import re
from collections import Counter

from app.brokerage_import.types import ParsedAccount

_INSTITUTION_ALIASES: dict[str, str] = {
    'schwab_bank': 'schwab',
}

# Account-type words in a statement's account title -> Ledger categories they fit,
# most specific first ("ROTH IRA" must not settle on plain 'ira').
_CATEGORY_HINTS: list[tuple[str, frozenset[str]]] = [
    (r'\broth\b', frozenset({'roth_ira'})),
    (r'\b401\s*\(?k\)?', frozenset({'401k', 'retirement'})),
    (r'\b403\s*\(?b\)?', frozenset({'retirement'})),
    (r'\bhsa\b', frozenset({'hsa'})),
    (r'\b529\b', frozenset({'529'})),
    (r'\bira\b', frozenset({'ira', 'retirement'})),
    (r'\bcash account\b|\bchecking\b|\bsavings\b', frozenset({'cash', 'checking', 'savings'})),
    (r'\b(individual|joint|brokerage|investment|utma|ugma|custodian|schwab one)\b',
     frozenset({'brokerage', 'investment'})),
]


def _canonical_institution(institution: str) -> str:
    return _INSTITUTION_ALIASES.get(institution, institution)


def category_hint(account_name: str) -> frozenset[str]:
    lowered = (account_name or '').lower()
    for pattern, categories in _CATEGORY_HINTS:
        if re.search(pattern, lowered):
            return categories
    return frozenset()


def _conflicts(ledger_account: dict, hint: frozenset[str]) -> bool:
    """A 529 statement shouldn't pre-select the lone brokerage account; unknown categories don't conflict."""
    category = ledger_account.get('category')
    return bool(hint and category and category not in hint)


def _same_institution(parsed: ParsedAccount, ledger_accounts: list[dict]) -> list[dict]:
    inst = _canonical_institution(parsed.institution)
    return [a for a in ledger_accounts if a.get('institution') and inst in a['institution'].strip().lower()]


def _exact_match(parsed: ParsedAccount, candidates: list[dict]) -> dict | None:
    if not parsed.account_number_last4:
        return None
    for a in candidates:
        acct_num = (a.get('account_number') or '').strip()
        if acct_num and acct_num[-4:] == parsed.account_number_last4:
            return a
    return None


def _type_guess(parsed: ParsedAccount, open_candidates: list[dict]) -> dict | None:
    hint = category_hint(parsed.account_name)
    fitting = [a for a in open_candidates if a.get('category') in hint]
    if len(fitting) == 1:
        return fitting[0]
    if len(open_candidates) == 1 and not _conflicts(open_candidates[0], hint):
        return open_candidates[0]
    return None


def suggest_matches(parsed_accounts: list[ParsedAccount], ledger_accounts: list[dict]) -> list[dict]:
    """
    ledger_accounts: [{'id', 'name', 'institution', 'account_number', 'category'}, ...]
    (institution/account_number/category may be None or empty)

    Returns one entry per parsed account, in order:
        {key, suggested_account_id, suggested_account_name, confidence,
         candidate_accounts: [{'id', 'name'}, ...]}
    confidence is 'exact' (account number) | 'institution_only' (one plausible
    account at that institution) | 'none'. A Ledger account is suggested for at
    most one parsed account, so a multi-account statement never pre-selects the
    same destination twice; exact matches claim theirs first.
    """
    same_inst = [_same_institution(p, ledger_accounts) for p in parsed_accounts]
    exact = [_exact_match(p, c) for p, c in zip(parsed_accounts, same_inst)]
    claimed = {e['id'] for e in exact if e}

    # A Ledger account that would be the guess for two statement accounts (an
    # Individual and a UTMA both look like brokerage) is ambiguous: guess neither.
    guesses = [
        None if e else _type_guess(p, [a for a in c if a['id'] not in claimed])
        for p, c, e in zip(parsed_accounts, same_inst, exact)
    ]
    guess_counts = Counter(g['id'] for g in guesses if g)

    results = []
    for parsed, candidates, exact_match, guess in zip(parsed_accounts, same_inst, exact, guesses):
        if exact_match:
            suggestion, confidence = exact_match, 'exact'
        elif guess and guess_counts[guess['id']] == 1:
            suggestion, confidence = guess, 'institution_only'
        else:
            suggestion, confidence = None, 'none'
        results.append({
            'key': parsed.key,
            'suggested_account_id': suggestion['id'] if suggestion else None,
            'suggested_account_name': suggestion['name'] if suggestion else None,
            'confidence': confidence,
            'candidate_accounts': [{'id': a['id'], 'name': a['name']} for a in candidates],
        })
    return results
