"""Score & explain next-best-product with the trained LightGBM models.

Loaded once (process-cached), then used in the request path to rank the products a
customer does NOT hold, each with a human-readable reason built from the model's own
feature attributions (LightGBM ``pred_contrib`` — exact per-prediction SHAP values, no
extra dependency). If no models are on disk (fresh checkout / mock mode) the caller
falls back to the rule engine, so the app always works.
"""
from __future__ import annotations

from .. import brand
import json
import logging
from functools import lru_cache
from pathlib import Path

import lightgbm as lgb
import math

import numpy as np
import pandas as pd

from . import features as F
from . import ranking
from .train import manifest_path, models_dir

logger = logging.getLogger(__name__)

def _num_phrase(col: str, value: float) -> str | None:
    """A numeric driver said as the customer's ACTUAL value, after "this customer has".

    A positive contribution only means the feature pushed the score up, not that the
    value is high: a customer of five months was told they had "a
    long-standing relationship" (2026-11-30). So the phrase states the value, and a
    driver that cannot be said truthfully (no balance, under a year) is not cited."""
    v = float(value or 0)
    if col == 'tenure_years':
        if v < 1:
            return None
        years = int(v)
        return f"{years} year{'s' if years != 1 else ''} with us"
    if col in ('log_dep_bal', 'log_loan_bal'):
        bal = math.expm1(v)
        if bal < 1:
            return None
        what = 'deposits' if col == 'log_dep_bal' else 'a loan balance'
        return f'{what} of KES {bal:,.0f}'
    if col == 'segment':
        return 'a profile typical of their segment'
    return None


_NUM_COLS = ('log_dep_bal', 'log_loan_bal', 'tenure_years', 'segment')
# Phrasing for product flags — only cited when the customer actually holds the product.
_FLAG_HELD_PHRASE = {
    'current': 'a current account', 'savings': 'a savings account',
    'mortgage': 'a mortgage', 'asset_finance': 'asset finance', 'overdraft': 'an overdraft',
    'ipf': 'insurance premium finance', 'cash_cover': 'cash cover', 'trade': 'trade finance',
    'unsecured': 'an unsecured loan',
}


class PropensityModel:
    def __init__(self, manifest: dict, boosters: dict[str, lgb.Booster]):
        self.manifest = manifest
        self.boosters = boosters
        self.labels = manifest.get('product_labels', F.PRODUCT_LABELS)
        self.products_meta = manifest.get('products', {})

    @property
    def is_ready(self) -> bool:
        return bool(self.boosters)

    def _score_one(self, target: str, row: dict) -> tuple[float, tuple[str, str]]:
        booster = self.boosters[target]
        cols = self.products_meta[target]['features']
        cat = self.products_meta[target].get('categorical', [])
        X = pd.DataFrame([{c: row.get(c) for c in cols}])
        for c in cat:
            X[c] = X[c].astype('category')
        # A booster saved from an LGBMClassifier with the binary objective returns the
        # positive-class probability directly.
        prob = float(booster.predict(X)[0])
        prob = min(1.0, max(0.0, prob))
        reason = self._explain(target, X, cols)
        return prob, reason

    def _explain(self, target: str, X: pd.DataFrame, cols: list[str]) -> tuple[str, str]:
        """Top positive contributors for THIS prediction → ``(sentence, short)``.

        Product-flag drivers are only named when the customer actually holds them, so
        the reason never cites a product they lack. The short form is the drivers on
        their own, for a table column where the sentence would truncate to its
        boilerplate opening and every row would read identically."""
        label = self.labels.get(target, target)
        try:
            contrib = self.boosters[target].predict(X, pred_contrib=True)[0]  # len = n_feat + 1
        except Exception:
            return (f'Model flags {label} as a strong fit for this customer.',
                    'Strong model fit')
        row = X.iloc[0]
        pairs = sorted(zip(cols, contrib[:-1]), key=lambda kv: kv[1], reverse=True)
        drivers: list[str] = []
        for col, val in pairs:
            if val <= 0:
                continue
            if col in _NUM_COLS:
                phrase = _num_phrase(col, row.get(col, 0) if col != 'segment' else 0)
                if phrase:
                    drivers.append(phrase)
            elif col in _FLAG_HELD_PHRASE and int(row.get(col, 0)) == 1:
                drivers.append(_FLAG_HELD_PHRASE[col])
            if len(drivers) == 2:
                break
        if not drivers:
            return (f'{label} fits this customer’s overall profile versus similar customers.',
                    'Overall profile match')
        joined = ' and '.join(drivers)
        # Two forms of the same fact. The long one is the sentence an RM reads on the
        # customer page; the short one is what fits a table column. The worklist used
        # to truncate the long form, and since every reason opens with the same
        # nineteen words of preamble, every row showed the identical string
        # "Recommended because this customer has a profil…" and the part that
        # actually differs — the driver — never appeared.
        return (
            f'Recommended because this customer has {joined} — customers with this '
            f'profile typically hold {label.lower()}.',
            joined[0].upper() + joined[1:],
        )

    def recommend(self, row: dict, *, limit: int = 3) -> list[dict]:
        """Rank the customer's UN-held target products by propensity, with reasons.

        Scores every un-held product, then hands the raw scores to the selection policy
        (:mod:`ranking`): drop products whose model can't discriminate, calibrate the
        rest to comparable probabilities, and keep only those clearing the confidence
        floor. The result can be shorter than ``limit`` — or empty — on purpose: a thin
        or ambiguous profile yields no confident pick, and the caller then falls back to
        the transparent rules rather than forcing a generic match."""
        held = row.get('_held', set())
        scored = []
        for target, booster in self.boosters.items():
            if target in held:
                continue   # already has it — not a recommendation
            try:
                prob, (reason, reason_short) = self._score_one(target, row)
            except Exception:
                logger.exception('scoring failed for %s', target)
                continue
            scored.append({
                'product': target,
                'product_name': self.labels.get(target, target),
                'domain': brand.DOMAIN_LABELS['bank'],
                'score': round(prob, 4),
                'reason': reason,
                'reason_short': reason_short,
                'rule_id': 'ml.lgbm-v1',
            })
        return ranking.select(scored, self.products_meta, limit=limit)


@lru_cache(maxsize=1)
def load_model() -> PropensityModel | None:
    """Load the manifest + boosters once. Returns None when nothing is trained yet."""
    mpath, mdir = manifest_path(), models_dir()
    if not mpath.exists():
        return None
    try:
        manifest = json.loads(mpath.read_text())
    except Exception:
        logger.exception('could not read model manifest')
        return None
    boosters: dict[str, lgb.Booster] = {}
    for target, meta in manifest.get('products', {}).items():
        if not meta.get('trained'):
            continue
        path = mdir / f'{target}.txt'
        if path.exists():
            try:
                boosters[target] = lgb.Booster(model_file=str(path))
            except Exception:
                logger.exception('could not load booster %s', target)
    if not boosters:
        return None
    return PropensityModel(manifest, boosters)


def reset_model_cache() -> None:
    load_model.cache_clear()
