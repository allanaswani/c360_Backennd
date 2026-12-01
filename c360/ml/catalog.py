"""What the next-best-product model recommends: HFCB's real product families.

v1 recommended "Savings Account" and "Current Account" - names the bank does not sell.
These families are the products on hfcb.co.ke (read 2026-12-01), each mapped to the
core-banking product codes (``id_product``) that book it. The codes come from the
product tree (``w_dim_product``) and from what was actually opened between 24 Nov 2025
and 23 Nov 2026 (e.g. 8,938 Biashara current, 6,374 Malipo, 3,419 Fanaka, 556
unsecured personal loans). The tree alone is too coarse to use: it files Target
Savings under term deposits, asset finance under consumer loans and IPF twice.

Left out on purpose:
* Mobile / Whizz loans - Whizz scores those and sets the limit (see c360/activity.py T5).
* Staff products - staff are not a cross-sell audience; holders are excluded entirely.
* Foreign-currency, custodial, escrow, memo and institutional accounts - not retail
  cross-sell, and too few openings to learn from.
"""
from __future__ import annotations

_SITE = 'https://hfcb.co.ke'

#: key -> family definition. ``who``: 'any' or 'individual' (cust_type 1 only).
#: ``adult``: only scored for customers 18 or over (or of unknown age).
FAMILIES: dict[str, dict] = {
    'malipo_salary': {
        'label': 'Malipo Salary Account', 'kind': 'deposit', 'who': 'individual', 'adult': True,
        'codes': {31810},
        'url': f'{_SITE}/banking/save-invest/for-individuals/malipo-salary-account',
    },
    'personal_current': {
        'label': 'Kilele / personal current account', 'kind': 'deposit', 'who': 'individual', 'adult': True,
        'codes': {31808, 31718, 31703, 31600, 31581},
        'url': f'{_SITE}/banking/save-invest/for-individuals/kilele-current-account',
    },
    'business_current': {
        'label': 'Biashara / SME Biz current account', 'kind': 'deposit', 'who': 'any', 'adult': True,
        'codes': {31809, 31561, 31591, 31704, 31551, 31805, 31806},
        'url': f'{_SITE}/banking/save-invest/for-business/biashara-current-account',
    },
    'savings': {
        'label': 'Fanaka / Crossover savings', 'kind': 'deposit', 'who': 'any', 'adult': False,
        'codes': {31400, 31715, 31815, 31105, 31104},
        'url': f'{_SITE}/banking/save-invest/for-individuals/cross-over-fanaka-savings-account',
    },
    'target_savings': {
        'label': 'Target Savings', 'kind': 'deposit', 'who': 'individual', 'adult': False,
        'codes': {31206},
        'url': f'{_SITE}/banking/save-invest/for-individuals/target-savings',
    },
    'home_savings': {
        'label': 'Nyumba Yangu / Housing Development Bond', 'kind': 'deposit', 'who': 'individual', 'adult': True,
        'codes': {31310, 31202},
        'url': f'{_SITE}/banking/save-invest/for-individuals/nyumba-yangu',
    },
    'term_deposit': {
        'label': 'Fixed / Hybrid term deposit or call account', 'kind': 'deposit', 'who': 'any', 'adult': True,
        'codes': {31201, 31203, 31205, 31204},
        'url': f'{_SITE}/banking/save-invest/for-individuals/fixed-term-deposit',
    },
    'personal_loan': {
        'label': 'Personal loan', 'kind': 'loan', 'who': 'individual', 'adult': True,
        'codes': {40065, 40000, 40086, 40080, 40079, 40077, 40055, 40004, 40056, 40043, 40084,
                  40025, 40015, 40030},
        'url': f'{_SITE}/borrow',
    },
    'business_loan': {
        'label': 'Business loan / working capital', 'kind': 'loan', 'who': 'any', 'adult': True,
        'codes': {40049, 40050, 40085, 40105, 40083, 40007, 40104, 40123, 40119, 40120, 40121,
                  40006, 40088, 40051, 40058, 40034, 40057},
        'url': f'{_SITE}/borrow',
    },
    'mortgage': {
        'label': 'Home loan (mortgage)', 'kind': 'loan', 'who': 'any', 'adult': True,
        'codes': {40002, 40001, 40023, 40011, 40027, 40028, 40059, 40089, 40090, 40013, 40009,
                  40008, 40012, 40014, 40106, 40108, 40109, 40112, 40113, 40114},
        'url': f'{_SITE}/borrow/for-individuals/property-financing',
    },
    'plot_loan': {
        'label': 'Plot purchase loan', 'kind': 'loan', 'who': 'any', 'adult': True,
        'codes': {40010, 40107, 40118},
        'url': f'{_SITE}/borrow',
    },
    'asset_finance': {
        'label': 'Asset finance', 'kind': 'loan', 'who': 'any', 'adult': True,
        'codes': {40005, 40075, 40076, 40094},
        'url': f'{_SITE}/borrow',
    },
    'ipf': {
        'label': 'Insurance premium finance', 'kind': 'loan', 'who': 'any', 'adult': True,
        'codes': {40046, 40044},
        'url': f'{_SITE}/insurance',
    },
    'cash_cover': {
        'label': 'Cash-cover loan', 'kind': 'loan', 'who': 'any', 'adult': True,
        'codes': {40078},
        'url': f'{_SITE}/borrow',
    },
}

#: Holders of any of these are bank staff: excluded from training and scoring.
STAFF_CODES = {31111, 31705, 40016, 40017, 40018, 40019, 40020, 40021, 40022, 40024}
#: Whizz wallet (virtual mobile account) and mobile loans: features, never targets.
WHIZZ_WALLET_CODES = {31572}
MOBILE_LOAN_CODES = {40060, 40067, 40068, 40071, 40072, 40073, 40081, 40095, 40096, 40097,
                     40098, 40135}
#: Deposit balances by kind, for the balance features.
CURRENT_CODES = FAMILIES['personal_current']['codes'] | FAMILIES['business_current']['codes'] | {31810}
SAVINGS_CODES = (FAMILIES['savings']['codes'] | FAMILIES['target_savings']['codes']
                 | FAMILIES['home_savings']['codes'])
TERM_CODES = FAMILIES['term_deposit']['codes']

#: Deposit statuses that mean the account is still held (the snapshot also keeps
#: closed accounts: 729,409 'Closed by Cust.' rows on 24 Nov 2025).
OPEN_DEPOSIT_STATUSES = ('Active', 'Dormant', 'Blocked')


def label(key: str) -> str:
    return FAMILIES[key]['label']


def codes_sql(codes) -> str:
    return ','.join(str(int(c)) for c in sorted(codes))
