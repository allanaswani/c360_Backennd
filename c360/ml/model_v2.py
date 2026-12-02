"""Score next-best-product model v2 and say why, in the customer's own numbers.

A family is offered only when all of these hold:
1. The family's model beat the segment baseline out of time where it matters: its
   top 5% lift exceeds the baseline's, is >= MIN_MODEL_LIFT, and AUC >= MIN_MODEL_AUC.
2. The customer is eligible (not holding it, right customer type, adult products to
   adults) - the same rules the model was trained under.
3. The customer's calibrated chance clears MIN_P and is at least MIN_LIFT times the
   bank-wide rate for that product.

The pitch states the chance as a frequency ("about 1 in 12 customers scored like this
opened one within six months, against 1 in 400 across the bank") and lists the
customer's actual facts that pushed the score up. Nothing is praised that is not true.
"""
from __future__ import annotations

import json
import logging
import math
import os
from functools import lru_cache

import lightgbm as lgb
import numpy as np
import pandas as pd

from .. import activity as activity_shape
from .. import brand
from . import catalog as C
from .train_v2 import manifest_path, models_dir

logger = logging.getLogger(__name__)

RULE_ID = 'ml.nbp-v2'


def _env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


MIN_MODEL_LIFT = _env('C360_NBP_MIN_MODEL_LIFT', 2.0)
MIN_MODEL_AUC = _env('C360_NBP_MIN_MODEL_AUC', 0.65)
#: Floor on the calibrated chance. Was 0.01, which sat above the top-5% hit rate of
#: six of the seven usable models (base rates are 1 in 1,000 to 1 in 7,000), so only
#: about 1 in 4 ACTIVE customers ever got a pick (sample of 1,490, 2026-12-02).
#: At 1 in 333, with lift >= 3 kept, it is about 7 in 10.
MIN_P = _env('C360_NBP_MIN_P', 0.003)
MIN_LIFT = _env('C360_NBP_MIN_LIFT', 3.0)


# --------------------------------------------------------------------------- wording
def _kes(v: float) -> str:
    return f'KES {v:,.0f}'


def driver_phrase(col: str, value) -> str | None:
    """A model input, said as this customer's fact. None when it cannot be said
    truthfully or is not worth saying (a zero, an unknown)."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    v = float(value)
    money = {'log_dep_bal': 'deposits of', 'log_cur_bal': 'current-account balance of',
             'log_sav_bal': 'savings of', 'log_term_bal': 'term deposits of', 'log_loan_bal': 'loans of'}
    if col in money:
        amt = math.expm1(v)
        return f'{money[col]} {_kes(amt)}' if amt >= 1 else None
    if col == 'tenure_years':
        return 'joined within the last year' if v < 1 else f'{int(v)} year{"s" if int(v) != 1 else ""} with us'
    if col == 'age':
        return f'aged {int(v)}' if 18 <= v < 100 else None
    if col == 'days_since_trx':
        if v >= 3650:
            return None
        return 'transacted in the last month' if v <= 30 else f'last transacted {int(v)} days ago'
    if col == 'is_business':
        return 'a business customer' if v else None
    if col == 'has_employer':
        return 'an employer on record' if v else None
    if col == 'whizz_wallet':
        return 'uses the Whizz wallet' if v else None
    if col == 'mobile_loan':
        return 'an active Whizz mobile loan' if v else None
    if col == 'max_overdue':
        return f'a loan {int(v)} days overdue' if v > 0 else None
    if col in ('n_dep', 'n_dep_active', 'n_loans'):
        n = int(v)
        if n <= 0:
            return None
        what = {'n_dep': 'account', 'n_dep_active': 'active account', 'n_loans': 'loan'}[col]
        return f'{n} {what}{"s" if n != 1 else ""}'
    if col == 'n_txn':
        return f'{int(v)} transactions in the last 90 days' if v > 0 else None
    if col.startswith('n_'):
        cat = col[2:]
        lab = activity_shape.CATEGORY_LABELS.get(cat)
        return f'{lab}: {int(v)} in the last 90 days' if lab and v > 0 else None
    if col.startswith('log_v_'):
        cat = col[6:]
        lab = activity_shape.CATEGORY_LABELS.get(cat)
        amt = math.expm1(v)
        return f'{lab}: {_kes(amt)} in the last 90 days' if lab and amt >= 1 else None
    if col.startswith('h_'):
        key = col[2:]
        return f'holds {C.FAMILIES[key]["label"]}' if v and key in C.FAMILIES else None
    return None


def one_in(p: float) -> str:
    if p <= 0:
        return 'very few'
    n = max(1, round(1 / p))
    return f'about 1 in {n:,}'


# --------------------------------------------------------------------------- model
class NBPModel:
    def __init__(self, manifest: dict, boosters: dict[str, lgb.Booster]):
        self.m = manifest
        self.boosters = boosters
        self.segments = manifest.get('segments') or ['Unsegmented']
        self.horizon = int(manifest.get('horizon_days') or 182)

    @property
    def is_ready(self) -> bool:
        return bool(self.usable_families())

    def usable_families(self) -> list[str]:
        out = []
        for k, meta in self.m.get('families', {}).items():
            x = meta.get('metrics') or {}
            # Usable only if, out of time, its top 5% beat the segment baseline's top 5%
            # - the part of the list an RM actually works. (Malipo and Biashara current
            # did not once the leaky employer/segment inputs were removed, 2026-12-01.)
            if (meta.get('trained') and k in self.boosters
                    and (x.get('lift_at_5pct') or 0) >= MIN_MODEL_LIFT
                    and (x.get('auc') or 0) >= MIN_MODEL_AUC
                    and (x.get('lift_at_5pct') or 0) > (x.get('baseline_lift_at_5pct') or 0)):
                out.append(k)
        return out

    def _frame(self, row: dict, cols: list[str]) -> pd.DataFrame:
        df = pd.DataFrame([{c: row.get(c) for c in cols}])
        for c in cols:
            if c != 'segment':
                df[c] = pd.to_numeric(df[c], errors='coerce').astype('float32')
        if 'segment' in cols:
            seg = str(row.get('segment') or 'Unsegmented')
            df['segment'] = pd.Categorical([seg if seg in self.segments else 'Unsegmented'],
                                           categories=self.segments)
        return df

    def _eligible(self, row: dict, key: str) -> bool:
        fam = C.FAMILIES[key]
        if float(row.get(f'h_{key}') or 0):
            return False
        if fam['who'] == 'individual' and float(row.get('is_business') or 0):
            return False
        age = row.get('age')
        if fam['adult'] and age is not None and not (isinstance(age, float) and math.isnan(age)) and age < 18:
            return False
        return True

    def score(self, row: dict) -> list[dict]:
        """Every usable, eligible family with its calibrated chance and lift."""
        out = []
        for key in self.usable_families():
            if not self._eligible(row, key):
                continue
            meta = self.m['families'][key]
            cols = meta['features']
            X = self._frame(row, cols)
            raw = float(self.boosters[key].predict(X)[0])
            cal = meta.get('calibration')
            p = float(np.interp(raw, cal['x'], cal['y'])) if cal else raw
            base = float(meta['metrics']['base_rate'] or 0)
            out.append({'key': key, 'p': p, 'base': base, 'lift': (p / base) if base else None,
                        'X': X, 'cols': cols})
        return out

    def _drivers(self, key: str, X: pd.DataFrame, cols: list[str], row: dict, n: int = 3) -> list[str]:
        try:
            contrib = self.boosters[key].predict(X, pred_contrib=True)[0][:-1]
        except Exception:
            return []
        out: list[str] = []
        for col, val in sorted(zip(cols, contrib), key=lambda kv: kv[1], reverse=True):
            if val <= 0 or len(out) >= n:
                break
            if col == 'segment':
                ph = f'a {str(row.get("segment") or "").title()} customer' if row.get('segment') else None
            else:
                ph = driver_phrase(col, row.get(col))
            if ph and ph not in out:
                out.append(ph)
        return out

    def recommend(self, row: dict, *, limit: int = 3) -> list[dict]:
        picks = []
        for s in self.score(row):
            if s['p'] < MIN_P or s['lift'] is None or s['lift'] < MIN_LIFT:
                continue
            key = s['key']
            fam = C.FAMILIES[key]
            drivers = self._drivers(key, s['X'], s['cols'], row)
            months = round(self.horizon / 30.4)
            reason = (f"{one_in(s['p']).capitalize()} customers with this profile opened "
                      f"{fam['label']} within {months} months, against {one_in(s['base'])} "
                      f"across the bank ({s['lift']:.0f}x more likely).")
            picks.append({
                'product': key, 'product_name': fam['label'], 'domain': brand.DOMAIN_LABELS['bank'],
                'score': round(s['p'], 4), 'lift': round(s['lift'], 1), 'base_rate': round(s['base'], 5),
                'reason': reason,
                'reason_short': (drivers[0][0].upper() + drivers[0][1:]) if drivers else f"{s['lift']:.0f}x the bank rate",
                'evidence': drivers, 'url': fam['url'], 'horizon_days': self.horizon,
                'rule_id': RULE_ID,
            })
        picks.sort(key=lambda d: d['score'], reverse=True)
        return picks[:limit]


@lru_cache(maxsize=1)
def load_model() -> NBPModel | None:
    mpath, mdir = manifest_path(), models_dir()
    if not mpath.exists():
        return None
    try:
        manifest = json.loads(mpath.read_text())
    except Exception:
        logger.exception('could not read the v2 model manifest')
        return None
    boosters = {}
    for key, meta in manifest.get('families', {}).items():
        path = mdir / f'{key}.txt'
        if meta.get('trained') and path.exists():
            try:
                boosters[key] = lgb.Booster(model_file=str(path))
            except Exception:
                logger.exception('could not load v2 booster %s', key)
    if not boosters:
        return None
    return NBPModel(manifest, boosters)


def reset_model_cache() -> None:
    load_model.cache_clear()
