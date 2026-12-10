"""
Prévision des cours par apprentissage automatique (XGBoost) — module de Veille Bourse.

Principe (modèle « de panel », comme en gestion quantitative) :
  * un seul modèle par horizon (1 semaine, 1 mois, 3 mois) entraîné sur TOUS les titres et ~10 ans
    d'historique, ce qui lui donne des centaines de milliers d'exemples ;
  * ~50 variables calculées uniquement avec l'information disponible à chaque date (pas de fuite du futur) :
    rendements passés, volatilité, moyennes mobiles, RSI, Bollinger, distance aux plus bas / plus hauts,
    volume, liquidité, comportement par rapport à son marché, bêta, contexte macro (VIX, taux US 10 ans,
    pétrole, or, EUR/USD, USD/MAD, S&P 500, Euro Stoxx 50), calendrier, secteur, marché,
    sentiment de la presse (base des actualités) et ton de la presse mondiale (GDELT, depuis 2017) ;
  * XGBoost en régression quantile (10 %, 50 %, 90 %) pour la trajectoire médiane et l'intervalle à 80 %,
    et XGBoost en classification pour la probabilité de hausse ;
  * validation « walk-forward » : entraînement sur le passé, test sur la dernière année jamais vue,
    avec une purge de la durée de l'horizon entre les deux pour éviter tout chevauchement ;
  * explications par titre avec les contributions SHAP natives d'XGBoost.

Le modèle est ré-entraîné une fois par jour ; les prévisions sont recalculées à chaque exécution.
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

log = logging.getLogger("veille_bourse.ml")

HORIZONS_ML = {"1 semaine": 5, "1 mois": 21, "3 mois": 63}
QUANTILES = np.array([0.1, 0.5, 0.9])
MAX_LIGNES_TRAIN = 900_000
SEANCES_TEST = 252  # dernière année = période de test jamais vue pendant l'entraînement
MACRO = {"vix": "^VIX", "taux_us10": "^TNX", "petrole": "BZ=F", "or": "GC=F", "eurusd": "EURUSD=X",
         "usdmad": "MAD=X", "sp500": "^GSPC", "stoxx50": "^STOXX50E"}
GDELT_API = "https://api.gdeltproject.org/api/v2/doc/doc"
GDELT_PAR_EXECUTION = 15  # requêtes GDELT max par exécution (GDELT demande ~1 requête / 5 s)
GDELT_REFRESH_JOURS = 7
UA = {"User-Agent": "Mozilla/5.0 (veille-bourse; recherche personnelle)"}

PARAMS_XGB = dict(n_estimators=300, learning_rate=0.05, max_depth=5, min_child_weight=50, subsample=0.7,
                  colsample_bytree=0.7, reg_lambda=2.0, tree_method="hist", max_bin=128,
                  enable_categorical=True, n_jobs=-1, random_state=42)

# Libellés en français simple pour les explications
FEATURES_FR = {
    "r1": "la variation de la dernière séance", "r5": "la variation de la dernière semaine",
    "r21": "la variation du dernier mois", "r63": "la variation des 3 derniers mois",
    "r126": "la variation des 6 derniers mois", "r252": "la variation sur 1 an",
    "vol21": "l'agitation récente du cours (volatilité 1 mois)", "vol63": "la volatilité sur 3 mois",
    "vol_ratio": "l'accélération de la volatilité", "dist_mm20": "l'écart avec la moyenne 20 jours",
    "dist_mm50": "l'écart avec la moyenne 50 jours", "dist_mm200": "l'écart avec la moyenne 200 jours",
    "mm50_mm200": "la tendance de fond (MM50 vs MM200)", "rsi14": "le RSI (élan récent)",
    "pct_b": "la position dans les bandes de Bollinger", "dist_bas_1a": "la distance au plus bas sur 1 an",
    "dist_haut_1a": "la distance au plus haut sur 1 an", "dist_bas_3m": "la distance au plus bas sur 3 mois",
    "vol_z": "le volume échangé inhabituel", "illiquidite": "la faible liquidité du titre",
    "mkt_r21": "la tendance du marché sur 1 mois", "mkt_r63": "la tendance du marché sur 3 mois",
    "rel_r21": "la performance par rapport au marché (1 mois)", "rel_r63": "la performance par rapport au marché (3 mois)",
    "beta": "la sensibilité au marché (bêta)", "vix": "le niveau de peur sur les marchés (VIX)",
    "vix_chg21": "l'évolution de la peur sur les marchés", "taux_us10": "le niveau des taux d'intérêt américains",
    "taux_chg63": "l'évolution des taux d'intérêt", "petrole_r21": "l'évolution du pétrole",
    "or_r21": "l'évolution de l'or", "eurusd_r21": "l'évolution de l'euro face au dollar",
    "usdmad_r21": "l'évolution du dollar face au dirham", "sp500_r21": "la tendance de Wall Street",
    "stoxx50_r21": "la tendance des bourses européennes", "mois": "la période de l'année",
    "jour_semaine": "le jour de la semaine", "senti_7j": "le ton de la presse cette semaine",
    "senti_30j": "le ton de la presse ce mois-ci", "articles_30j": "le nombre d'articles de presse",
    "gdelt_ton_30j": "le ton de la presse mondiale (GDELT)", "gdelt_ton_chg": "l'évolution du ton de la presse mondiale",
    "marche": "le marché (Maroc / Europe / USA)", "secteur": "le secteur d'activité", "type": "le type de titre (action / ETF)",
}
CATEGORIELLES = ["marche"]


# --------------------------------------------------------------------------------------
# Données externes
# --------------------------------------------------------------------------------------
def charger_macro(annees: int = 10) -> pd.DataFrame:
    """Séries macro-financières quotidiennes (Yahoo Finance)."""
    import yfinance as yf

    try:
        brut = yf.download(list(MACRO.values()), period=f"{annees}y", auto_adjust=True, progress=False,
                           group_by="ticker", threads=True)
    except Exception as e:  # noqa: BLE001
        log.warning("Données macro indisponibles : %s", e)
        return pd.DataFrame()
    series = {}
    for nom, tk in MACRO.items():
        try:
            s = brut[tk]["Close"].dropna()
        except Exception:  # noqa: BLE001
            continue
        if len(s) < 100:
            continue
        idx = pd.DatetimeIndex(s.index)
        s.index = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()
        series[nom] = s[~s.index.duplicated(keep="last")]
    log.info("Macro : %d séries (%s)", len(series), ", ".join(series))
    return pd.DataFrame(series).sort_index()


def _requete_gdelt(t: Any) -> str:
    import re

    nom = t.recherche or re.sub(r"\s*\(.*?\)", "", t.nom).strip()
    q = f'"{nom}"'
    if t.marche == "MA":
        q += " sourcecountry:morocco"
    return q


def mettre_a_jour_gdelt(titres: list[Any], base: Path) -> None:
    """Ton moyen quotidien de la presse mondiale (GDELT, 65 langues, depuis 2017), en cache 7 jours.
    Au plus GDELT_PAR_EXECUTION titres par exécution, les plus anciens en premier."""
    dossier = base / "gdelt"
    dossier.mkdir(parents=True, exist_ok=True)
    maintenant = datetime.now()

    def age(t: Any) -> float:
        f = dossier / f"{t.identifiant}.csv"
        return (maintenant - datetime.fromtimestamp(f.stat().st_mtime)).days if f.exists() else 9999

    a_faire = sorted([t for t in titres if t.type != "etf" and age(t) >= GDELT_REFRESH_JOURS], key=age, reverse=True)
    for k, t in enumerate(a_faire[:GDELT_PAR_EXECUTION]):
        if k:
            time.sleep(5.5)  # politesse envers l'API GDELT
        try:
            r = requests.get(GDELT_API, timeout=60, headers=UA, params={
                "query": _requete_gdelt(t), "mode": "timelinetone", "format": "json",
                "startdatetime": "20170101000000",
                "enddatetime": datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")})
            r.raise_for_status()
            donnees = (r.json().get("timeline") or [{}])[0].get("data") or []
            lignes = [(str(d["date"])[:8], float(d["value"])) for d in donnees if d.get("value") is not None]
            df = pd.DataFrame(lignes, columns=["date", "ton"])
            df["date"] = pd.to_datetime(df["date"], format="%Y%m%d").dt.strftime("%Y-%m-%d")
            df.to_csv(dossier / f"{t.identifiant}.csv", index=False)
        except Exception as e:  # noqa: BLE001 — GDELT est un plus, jamais bloquant
            log.debug("GDELT %s : %s", t.nom, e)
            (dossier / f"{t.identifiant}.csv").touch()  # évite de re-solliciter tout de suite
    if a_faire:
        log.info("GDELT : %d titre(s) mis à jour, %d restant(s)", min(len(a_faire), GDELT_PAR_EXECUTION),
                 max(0, len(a_faire) - GDELT_PAR_EXECUTION))


def lire_gdelt(base: Path, ident: str) -> pd.Series | None:
    f = base / "gdelt" / f"{ident}.csv"
    if not f.exists() or f.stat().st_size < 20:
        return None
    try:
        df = pd.read_csv(f)
        s = pd.Series(df["ton"].to_numpy(dtype=float), index=pd.to_datetime(df["date"]))
        return s.sort_index() if len(s) > 30 else None
    except Exception:  # noqa: BLE001
        return None


def sentiment_quotidien(base: Path | None) -> dict[str, pd.DataFrame]:
    """Score moyen et nombre d'articles par jour et par titre, depuis la base des actualités."""
    if base is None or not (base / "actualites").exists():
        return {}
    fichiers = sorted((base / "actualites").glob("*.csv"))
    if not fichiers:
        return {}
    df = pd.concat([pd.read_csv(f) for f in fichiers], ignore_index=True)
    if df.empty:
        return {}
    if "score" not in df:
        df["score"] = np.nan
    df["score"] = pd.to_numeric(df["score"], errors="coerce").fillna(0.5 * pd.to_numeric(df["ton"], errors="coerce"))
    df["jour"] = pd.to_datetime(df["date_publication"].astype(str).str[:10], errors="coerce")
    g = df.dropna(subset=["jour"]).groupby(["id", "jour"])["score"].agg(["sum", "count"])
    return {ident: sous.droplevel(0) for ident, sous in g.groupby(level=0)}


# --------------------------------------------------------------------------------------
# Variables explicatives
# --------------------------------------------------------------------------------------
def _rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    g = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    p = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + g / p.replace(0, np.nan))


def rendements_marche(series: dict[str, tuple[Any, pd.DataFrame]]) -> dict[str, pd.Series]:
    """Indice « maison » par marché : moyenne équipondérée des rendements journaliers des titres."""
    par_marche: dict[str, list[pd.Series]] = {}
    for t, df in series.values():
        if t.type == "etf":
            continue
        par_marche.setdefault(t.marche, []).append(np.log(df["Close"]).diff().rename(t.identifiant))
    return {m: pd.concat(l, axis=1).mean(axis=1, skipna=True) for m, l in par_marche.items() if l}


def features_titre(t: Any, df: pd.DataFrame, macro: pd.DataFrame, mkt: pd.Series | None,
                   senti: pd.DataFrame | None, gdelt: pd.Series | None) -> pd.DataFrame:
    c, lo, hi = df["Close"].astype(float), df["Low"].astype(float), df["High"].astype(float)
    v = df["Volume"].astype(float)
    lr = np.log(c)
    f = pd.DataFrame(index=df.index)
    for k in (1, 5, 21, 63, 126, 252):
        f[f"r{k}"] = lr - lr.shift(k)
    r1 = lr.diff()
    f["vol21"] = r1.rolling(21).std() * math.sqrt(252)
    f["vol63"] = r1.rolling(63).std() * math.sqrt(252)
    f["vol_ratio"] = f["vol21"] / f["vol63"]
    mm20, mm50, mm200 = c.rolling(20).mean(), c.rolling(50).mean(), c.rolling(200).mean()
    f["dist_mm20"], f["dist_mm50"], f["dist_mm200"] = c / mm20 - 1, c / mm50 - 1, c / mm200 - 1
    f["mm50_mm200"] = mm50 / mm200 - 1
    f["rsi14"] = _rsi(c)
    ec = c.rolling(20).std()
    f["pct_b"] = (c - (mm20 - 2 * ec)) / (4 * ec).replace(0, np.nan)
    f["dist_bas_1a"] = c / lo.rolling(252, min_periods=120).min() - 1
    f["dist_haut_1a"] = c / hi.rolling(252, min_periods=120).max() - 1
    f["dist_bas_3m"] = c / lo.rolling(63, min_periods=40).min() - 1
    lv = np.log1p(v.where(v > 0))
    f["vol_z"] = (lv - lv.rolling(63, min_periods=20).mean()) / lv.rolling(63, min_periods=20).std()
    f["illiquidite"] = np.log1p((r1.abs() / (v * c).replace(0, np.nan)).rolling(21, min_periods=10).mean() * 1e9)
    if mkt is not None:
        m = mkt.reindex(f.index).fillna(0)
        f["mkt_r21"], f["mkt_r63"] = m.rolling(21).sum(), m.rolling(63).sum()
        f["rel_r21"], f["rel_r63"] = f["r21"] - f["mkt_r21"], f["r63"] - f["mkt_r63"]
        f["beta"] = r1.rolling(126, min_periods=60).cov(m) / m.rolling(126, min_periods=60).var()
    if not macro.empty:
        # décalage d'une séance : Wall Street clôture après Casablanca et l'Europe → aucune information « du futur »
        mac = macro.reindex(macro.index.union(f.index)).ffill(limit=5).shift(1).reindex(f.index)
        if "vix" in mac:
            f["vix"] = mac["vix"]
            f["vix_chg21"] = np.log(mac["vix"]).diff(21)
        if "taux_us10" in mac:
            f["taux_us10"] = mac["taux_us10"]
            f["taux_chg63"] = mac["taux_us10"].diff(63)
        for nom in ("petrole", "or", "eurusd", "usdmad", "sp500", "stoxx50"):
            if nom in mac:
                f[f"{nom}_r21"] = np.log(mac[nom]).diff(21)
    f["mois"] = f.index.month
    f["jour_semaine"] = f.index.dayofweek
    # Sentiment de la presse (base des actualités) : moyennes glissantes calendaires
    if senti is not None and not senti.empty:
        jours = pd.date_range(min(senti.index.min(), f.index.min()), f.index.max())
        s_sum = senti["sum"].reindex(jours, fill_value=0)
        s_cnt = senti["count"].reindex(jours, fill_value=0)
        n7, n30 = s_cnt.rolling(7).sum(), s_cnt.rolling(30).sum()
        f["senti_7j"] = (s_sum.rolling(7).sum() / n7.replace(0, np.nan)).reindex(f.index)
        f["senti_30j"] = (s_sum.rolling(30).sum() / n30.replace(0, np.nan)).reindex(f.index)
        f["articles_30j"] = n30.reindex(f.index)
        # avant le début de la collecte, l'information n'existe pas : valeur manquante (gérée par XGBoost)
        debut = senti.index.min()
        f.loc[f.index < debut, ["senti_7j", "senti_30j", "articles_30j"]] = np.nan
    else:
        f["senti_7j"] = f["senti_30j"] = f["articles_30j"] = np.nan
    # Ton de la presse mondiale (GDELT)
    if gdelt is not None and len(gdelt) > 30:
        g = gdelt.resample("D").mean().ffill(limit=10)
        g30, g90 = g.rolling(30, min_periods=10).mean(), g.rolling(90, min_periods=30).mean()
        f["gdelt_ton_30j"] = g30.reindex(f.index)
        f["gdelt_ton_chg"] = (g30 - g90).reindex(f.index)
    else:
        f["gdelt_ton_30j"] = f["gdelt_ton_chg"] = np.nan
    f["marche"] = t.marche  # le secteur n'est pas utilisé : il ferait « apprendre par cœur » les secteurs du passé
    for nom, n in HORIZONS_ML.items():
        f[f"y_{n}"] = lr.shift(-n) - lr
    f["id"] = t.identifiant
    f["cours"] = c
    return f.iloc[200:]  # la MM200 et les fenêtres longues doivent être définies


def construire_panel(series: dict[str, tuple[Any, pd.DataFrame]], macro: pd.DataFrame,
                     base: Path | None) -> pd.DataFrame:
    mkt = rendements_marche(series)
    senti = sentiment_quotidien(base)
    morceaux = []
    for ident, (t, df) in series.items():
        if len(df) < 320:
            continue
        g = lire_gdelt(base, ident) if base is not None else None
        try:
            morceaux.append(features_titre(t, df, macro, mkt.get(t.marche), senti.get(ident), g))
        except Exception as e:  # noqa: BLE001
            log.warning("Variables impossibles pour %s : %s", t.nom, e)
    if not morceaux:
        return pd.DataFrame()
    panel = pd.concat(morceaux)
    panel.index.name = "date"
    panel = panel.reset_index()
    flottants = panel.select_dtypes("float64").columns
    panel[flottants] = panel[flottants].astype("float32")  # mémoire divisée par 2 (univers élargi)
    for col in CATEGORIELLES:
        panel[col] = panel[col].astype("category")
    return panel.replace([np.inf, -np.inf], np.nan)


def colonnes_features(panel: pd.DataFrame) -> list[str]:
    exclues = {"date", "id", "cours"} | {c for c in panel.columns if c.startswith("y_")}
    return [c for c in panel.columns if c not in exclues]


# --------------------------------------------------------------------------------------
# Entraînement, validation walk-forward, métriques
# --------------------------------------------------------------------------------------
def _auc(y: np.ndarray, p: np.ndarray) -> float | None:
    y = y.astype(bool)
    n1, n0 = y.sum(), (~y).sum()
    if n1 == 0 or n0 == 0:
        return None
    rangs = pd.Series(p).rank().to_numpy()
    return float((rangs[y].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def _metriques(test: pd.DataFrame, y: str) -> dict[str, Any]:
    reel, med = test[y].to_numpy(), test["q50"].to_numpy()
    nz = reel != 0
    part_hausse = float((reel > 0).mean())
    ic_dates = []
    ls = []
    for _, g in test.groupby("date"):
        if len(g) >= 10:
            ic = g["q50"].rank().corr(g[y].rank())
            if pd.notna(ic):
                ic_dates.append(ic)
            q = g["q50"].quantile([0.2, 0.8])
            haut, bas = g[g["q50"] >= q.iloc[1]][y].mean(), g[g["q50"] <= q.iloc[0]][y].mean()
            if pd.notna(haut) and pd.notna(bas):
                ls.append(haut - bas)
    return {
        "n": int(len(test)),
        "precision_direction": float((np.sign(med[nz]) == np.sign(reel[nz])).mean()) if nz.any() else None,
        "precision_hasard": max(part_hausse, 1 - part_hausse),
        "part_hausse": part_hausse,
        "auc": _auc(reel > 0, test["proba"].to_numpy()),
        "ic_rang": float(np.mean(ic_dates)) if ic_dates else None,
        "couverture_80": float(((reel >= test["q10"]) & (reel <= test["q90"])).mean()),
        "erreur_mediane_pct": float(np.mean(np.abs(med - reel)) * 100),
        "erreur_naive_pct": float(np.mean(np.abs(reel)) * 100),
        "ecart_top_bas_quintile_pct": float(np.mean(ls) * 100) if ls else None,
    }


def _modeles(xgb: Any) -> tuple[Any, Any]:
    clf = xgb.XGBClassifier(objective="binary:logistic", eval_metric="logloss", **PARAMS_XGB)
    reg = xgb.XGBRegressor(objective="reg:quantileerror", quantile_alpha=QUANTILES, **PARAMS_XGB)
    return clf, reg


def _predire(clf: Any, reg: Any, X: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    proba = clf.predict_proba(X)[:, 1]
    q = np.sort(np.asarray(reg.predict(X)).reshape(len(X), -1), axis=1)  # évite les quantiles croisés
    return proba, q


def entrainer(panel: pd.DataFrame, dossier: Path) -> dict[str, Any]:
    """Validation walk-forward puis entraînement final sur tout l'historique. Sauvegarde modèles et métriques."""
    import xgboost as xgb

    dossier.mkdir(parents=True, exist_ok=True)
    feats = colonnes_features(panel)
    metriques: dict[str, Any] = {"date": date.today().isoformat(), "horizons": {}, "importance": {},
                                 "variables": len(feats), "titres": int(panel["id"].nunique()),
                                 "lignes": int(len(panel))}
    dates = np.sort(panel["date"].unique())
    for nom, n in HORIZONS_ML.items():
        t0 = time.time()
        y = f"y_{n}"
        data = panel[panel[y].notna()]
        d_cible = np.sort(data["date"].unique())
        if len(d_cible) < SEANCES_TEST + 400:
            log.warning("Historique insuffisant pour l'horizon %s", nom)
            continue
        debut_test = d_cible[-SEANCES_TEST]
        purge = dates[max(0, np.searchsorted(dates, debut_test) - n)]  # écart = horizon : aucune fuite
        train = data[data["date"] < purge]
        pas = max(2, int(np.ceil(len(train) / MAX_LIGNES_TRAIN)))  # ≤ ~900 000 lignes, quel que soit l'univers
        train = train[train["date"].isin(d_cible[::pas])]
        test = data[data["date"] >= debut_test].copy()
        clf, reg = _modeles(xgb)
        clf.fit(train[feats], train[y] > 0)
        reg.fit(train[feats], train[y])
        test["proba"], q = _predire(clf, reg, test[feats])
        test["q10"], test["q50"], test["q90"] = q[:, 0], q[:, 1], q[:, 2]
        m = _metriques(test, y)
        m["par_marche"] = {mk: _metriques(g, y) for mk, g in test.groupby("marche", observed=True) if len(g) > 200}
        m["par_titre"] = {}
        for ident, g in test.groupby("id"):
            nz = g[y] != 0
            if nz.sum() >= 30:
                m["par_titre"][str(ident)] = round(float((np.sign(g["q50"][nz]) == np.sign(g[y][nz])).mean()), 3)
        m["periode_test"] = [str(pd.Timestamp(debut_test).date()), str(pd.Timestamp(d_cible[-1]).date())]
        metriques["horizons"][nom] = m
        # Modèle final : tout l'historique disponible
        final = data[data["date"].isin(d_cible[::max(2, int(np.ceil(len(data) / MAX_LIGNES_TRAIN)))])]
        clf, reg = _modeles(xgb)
        clf.fit(final[feats], final[y] > 0)
        reg.fit(final[feats], final[y])
        clf.save_model(dossier / f"clf_{n}.ubj")
        reg.save_model(dossier / f"q_{n}.ubj")
        gain = clf.get_booster().get_score(importance_type="gain")
        total = sum(gain.values()) or 1
        metriques["importance"][nom] = [
            {"variable": k, "libelle": FEATURES_FR.get(k, k), "part": round(v / total, 4)}
            for k, v in sorted(gain.items(), key=lambda kv: -kv[1])[:15]]
        log.info("ML %s : précision %.1f %% (hasard %.1f %%), AUC %s, IC %s — %.0f s", nom,
                 100 * (m["precision_direction"] or 0), 100 * m["precision_hasard"],
                 f"{m['auc']:.3f}" if m["auc"] else "—", f"{m['ic_rang']:.3f}" if m["ic_rang"] else "—",
                 time.time() - t0)
    meta = {"date": metriques["date"], "features": feats,
            "categories": {c: [str(x) for x in panel[c].cat.categories] for c in CATEGORIELLES}}
    (dossier / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return metriques


def _charger(dossier: Path) -> tuple[dict[str, Any], dict[int, tuple[Any, Any]]] | None:
    import xgboost as xgb

    f = dossier / "meta.json"
    if not f.exists():
        return None
    meta = json.loads(f.read_text(encoding="utf-8"))
    modeles = {}
    for n in HORIZONS_ML.values():
        if (dossier / f"clf_{n}.ubj").exists() and (dossier / f"q_{n}.ubj").exists():
            clf, reg = _modeles(xgb)
            clf.load_model(dossier / f"clf_{n}.ubj")
            reg.load_model(dossier / f"q_{n}.ubj")
            modeles[n] = (clf, reg)
    return (meta, modeles) if modeles else None


# --------------------------------------------------------------------------------------
# Prévisions du jour + explications
# --------------------------------------------------------------------------------------
def _explication(clf: Any, X: pd.DataFrame, feats: list[str]) -> list[list[dict[str, Any]]]:
    import xgboost as xgb

    contrib = clf.get_booster().predict(xgb.DMatrix(X[feats], enable_categorical=True), pred_contribs=True)
    sortie = []
    for ligne in contrib:
        vals = ligne[:-1]  # la dernière colonne est le biais
        ordre = np.argsort(-np.abs(vals))[:3]
        sortie.append([{"variable": feats[i], "libelle": FEATURES_FR.get(feats[i], feats[i]),
                        "effet": "hausse" if vals[i] > 0 else "baisse", "force": round(float(abs(vals[i])), 3)}
                       for i in ordre if abs(vals[i]) > 1e-4])
    return sortie


def fiable(metriques: dict[str, Any] | None, horizon: str, marche: str) -> bool:
    """Le modèle n'est utilisé dans les décisions que s'il a battu le hasard sur l'année de test."""
    if not metriques:
        return False
    h = metriques.get("horizons", {}).get(horizon) or {}
    m = h.get("par_marche", {}).get(marche) or h
    return bool(m.get("auc") and m["auc"] >= 0.55 and m.get("precision_direction") is not None
                and m["precision_direction"] >= m["precision_hasard"] + 0.02 and (m.get("ic_rang") or 0) > 0.02)


def executer_ml(resultats: list[Any], base: Path | None, dossier_modeles: Path, avec_externe: bool = True,
                forcer_entrainement: bool = False) -> dict[str, Any] | None:
    """Point d'entrée : prépare les données, (ré)entraîne si besoin (1 fois par jour), prévoit, explique."""
    series = {r.titre.identifiant: (r.titre, r.df_complet) for r in resultats if r.df_complet is not None}
    if len(series) < 20:
        log.warning("ML : trop peu de titres avec historique")
        return None
    macro = charger_macro() if avec_externe else pd.DataFrame()
    if avec_externe and base is not None:
        try:
            mettre_a_jour_gdelt([t for t, _ in series.values() if getattr(t, "origine", "config") == "config"], base)
        except Exception as e:  # noqa: BLE001
            log.warning("GDELT indisponible : %s", e)
    t0 = time.time()
    panel = construire_panel(series, macro, base)
    if panel.empty:
        return None
    log.info("ML : panel de %d lignes × %d variables (%.0f s)", len(panel), len(colonnes_features(panel)),
             time.time() - t0)
    fichier_metriques = (base or dossier_modeles) / "modele_metriques.json"
    charge = _charger(dossier_modeles)
    a_jour = (charge is not None and charge[0].get("date") == date.today().isoformat()
              and charge[0].get("features") == colonnes_features(panel) and fichier_metriques.exists())
    if forcer_entrainement or not a_jour:
        log.info("ML : entraînement du jour…")
        metriques = entrainer(panel, dossier_modeles)
        fichier_metriques.parent.mkdir(parents=True, exist_ok=True)
        fichier_metriques.write_text(json.dumps(metriques, ensure_ascii=False, indent=1), encoding="utf-8")
        charge = _charger(dossier_modeles)
    else:
        metriques = json.loads(fichier_metriques.read_text(encoding="utf-8"))
    if charge is None:
        return metriques
    meta, modeles = charge
    feats = meta["features"]
    dernier = panel.sort_values("date").groupby("id", observed=True).tail(1).set_index("id")
    for c in CATEGORIELLES:  # mêmes catégories qu'à l'entraînement
        dernier[c] = pd.Categorical(dernier[c].astype(str), categories=meta["categories"][c])
    par_id = {r.titre.identifiant: r for r in resultats}
    for nom, n in HORIZONS_ML.items():
        if n not in modeles:
            continue
        clf, reg = modeles[n]
        X = dernier[feats]
        proba, q = _predire(clf, reg, X)
        expl = _explication(clf, dernier, feats)
        for k, ident in enumerate(dernier.index):
            r = par_id.get(ident)
            if r is None:
                continue
            cours = float(dernier.iloc[k]["cours"])
            date_cible = (pd.Timestamp(dernier.iloc[k]["date"]) + pd.tseries.offsets.BDay(n)).date()
            prev = r.prevision if isinstance(getattr(r, "prevision", None), dict) else {}
            prev[nom] = {
                "seances": n, "date_cible": date_cible.isoformat(), "proba_hausse": round(float(proba[k]), 3),
                "rendement_median_pct": round(float(math.expm1(q[k, 1]) * 100), 2),
                "prix_median": round(cours * math.exp(q[k, 1]), 4),
                "prix_bas_80": round(cours * math.exp(q[k, 0]), 4), "prix_haut_80": round(cours * math.exp(q[k, 2]), 4),
                "facteurs": expl[k], "fiable": fiable(metriques, nom, r.titre.marche),
                "precision_titre": (metriques.get("horizons", {}).get(nom, {}).get("par_titre", {}) or {}).get(ident),
            }
            r.prevision = prev
    return metriques
