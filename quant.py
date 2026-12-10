"""
Outils quantitatifs de Veille Bourse : volatilité GJR-GARCH-t, régimes de marché (HMM), taux de change.

* GJR-GARCH(1,1) à innovations de Student (Glosten-Jagannathan-Runkle 1993) estimé par maximum de vraisemblance :
      r_t = mu + e_t,   e_t = sigma_t z_t,   z_t ~ t(nu) normalisée
      sigma²_t = omega + (alpha + gamma·1[e_{t-1}<0]) e²_{t-1} + beta sigma²_{t-1}
  « gamma » capte l'effet de levier : une baisse fait monter la volatilité plus qu'une hausse.
  Les résidus standardisés z_t sont exportés pour la « simulation historique filtrée » (Barone-Adesi et al. 1999),
  faite dans l'appli : on rejoue les vrais chocs du titre, remis à l'échelle de la volatilité du moment.
* Modèle de Markov caché gaussien à 3 états (calme, nerveux, crise) sur l'indice équipondéré de chaque marché,
  estimé par l'algorithme de Baum-Welch (EM) avec mise à l'échelle ; probabilités filtrées (sans regarder le futur).
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

log = logging.getLogger("veille_bourse.quant")

N_RESIDUS = 750          # résidus standardisés exportés par titre (~3 ans) pour la simulation
FENETRE_GARCH = 1500     # ~6 ans d'historique pour l'estimation
LIMITE_MA = 0.10         # seuils de variation quotidienne de la Bourse de Casablanca (±10 %)
ETATS = ["calme", "nerveux", "crise"]


# --------------------------------------------------------------------------------------
# GJR-GARCH(1,1)-t
# --------------------------------------------------------------------------------------
def _sigma2(params: np.ndarray, e: np.ndarray, var0: float) -> np.ndarray:
    from scipy.signal import lfilter

    omega, alpha, gamma, beta = params[1:5]
    e2 = e ** 2
    choc = omega + (alpha + gamma * (e < 0)) * e2
    entree = np.concatenate([[var0], choc[:-1]])  # sigma²_t dépend du choc de t-1
    s2 = lfilter([1.0], [1.0, -beta], entree)
    return np.maximum(s2, 1e-10)


def _nll(params: np.ndarray, r: np.ndarray, var0: float) -> float:
    from scipy.special import gammaln

    mu, nu = params[0], params[5]
    e = r - mu
    s2 = _sigma2(params, e, var0)
    # densité de Student normalisée (variance 1)
    c = gammaln((nu + 1) / 2) - gammaln(nu / 2) - 0.5 * math.log(math.pi * (nu - 2))
    ll = c - 0.5 * np.log(s2) - (nu + 1) / 2 * np.log1p(e ** 2 / (s2 * (nu - 2)))
    v = -float(np.sum(ll))
    return v if np.isfinite(v) else 1e12


def estimer_parametres(r: np.ndarray) -> list[float] | None:
    """Maximum de vraisemblance (SLSQP) ; r en % ; renvoie [mu, omega, alpha, gamma, beta, nu]."""
    from scipy.optimize import minimize

    if len(r) < 250 or np.std(r) == 0:
        return None
    var0 = float(np.var(r))
    x0 = np.array([np.mean(r), var0 * 0.05, 0.05, 0.05, 0.88, 6.0])
    bornes = [(-1, 1), (1e-6, 10 * var0), (0, 0.5), (0, 0.5), (0, 0.999), (2.05, 60)]
    contrainte = {"type": "ineq", "fun": lambda p: 0.999 - (p[2] + p[3] / 2 + p[4])}  # stationnarité
    try:
        res = minimize(_nll, x0, args=(r, var0), method="SLSQP", bounds=bornes, constraints=[contrainte],
                       options={"maxiter": 300, "ftol": 1e-8})
        if not np.isfinite(res.fun) or res.fun >= 1e12:
            raise ValueError(res.message)
        return [float(x) for x in res.x]
    except Exception as e:  # noqa: BLE001
        log.debug("GARCH : %s", e)
        return None


def _estimer_tache(r: np.ndarray) -> list[float] | None:  # pour le parallélisme
    return estimer_parametres(r)


def ajuster_garch(rendements: pd.Series, params: list[float] | None = None) -> dict[str, Any] | None:
    """GJR-GARCH-t sur des rendements logarithmiques quotidiens ; params = estimation déjà faite (cache du jour)."""
    r = rendements.dropna().to_numpy(dtype=float)[-FENETRE_GARCH:] * 100
    if len(r) < 250 or np.std(r) == 0:
        return None
    var0 = float(np.var(r))
    if params is None:
        params = estimer_parametres(r)
        if params is None:
            return None
    p = np.array(params)
    mu, omega, alpha, gamma, beta, nu = (float(x) for x in p)
    e = r - mu
    s2 = _sigma2(p, e, var0)
    z = e / np.sqrt(s2)
    z = (z - z.mean()) / z.std()  # résidus standardisés exacts (moyenne 0, variance 1)
    s2_suivant = omega + (alpha + gamma * (e[-1] < 0)) * e[-1] ** 2 + beta * s2[-1]
    persistance = alpha + gamma / 2 + beta
    # proche de 1, omega/(1-persistance) explose : on prend alors la variance observée
    var_lt = omega / (1 - persistance) if persistance < 0.99 else float(np.var(r))
    return {
        "mu": round(mu / 100, 7), "omega": round(omega / 1e4, 10), "alpha": round(alpha, 5),
        "gamma": round(gamma, 5), "beta": round(beta, 5), "nu": round(nu, 2),
        "s2": round(float(s2_suivant) / 1e4, 10),             # variance prévue pour la prochaine séance
        "vol_prevue_pct": round(math.sqrt(s2_suivant * 252), 2),
        "vol_long_terme_pct": round(math.sqrt(var_lt * 252), 2),
        "persistance": round(persistance, 4),
        "demi_vie_jours": round(math.log(0.5) / math.log(persistance), 1) if 0 < persistance < 1 else None,
        "z": [round(float(v), 3) for v in z[-N_RESIDUS:]],
        "n": int(len(r)), "_params": [round(float(x), 10) for x in p],
    }


def ewma_secours(rendements: pd.Series) -> dict[str, Any] | None:
    """RiskMetrics (lambda 0,94) si le GARCH ne converge pas : alpha=0,06, beta=0,94, omega=0."""
    r = rendements.dropna().to_numpy(dtype=float)[-FENETRE_GARCH:]
    if len(r) < 60 or np.std(r) == 0:
        return None
    s2 = np.empty_like(r)
    s2[0] = np.var(r)
    for i in range(1, len(r)):
        s2[i] = 0.94 * s2[i - 1] + 0.06 * r[i - 1] ** 2
    z = (r - r.mean()) / np.sqrt(np.maximum(s2, 1e-12))
    z = (z - z.mean()) / z.std()
    s2n = 0.94 * s2[-1] + 0.06 * r[-1] ** 2
    return {"mu": round(float(r.mean()), 7), "omega": 0.0, "alpha": 0.06, "gamma": 0.0, "beta": 0.94, "nu": None,
            "s2": round(float(s2n), 10), "vol_prevue_pct": round(math.sqrt(s2n * 252) * 100, 2),
            "vol_long_terme_pct": round(float(np.std(r)) * math.sqrt(252) * 100, 2), "persistance": 1.0,
            "demi_vie_jours": None, "z": [round(float(v), 3) for v in z[-N_RESIDUS:]], "n": int(len(r)),
            "modele": "EWMA"}


# --------------------------------------------------------------------------------------
# Modèle de Markov caché gaussien (Baum-Welch)
# --------------------------------------------------------------------------------------
def _densites(x: np.ndarray, mu: np.ndarray, sd: np.ndarray) -> np.ndarray:
    return np.exp(-0.5 * ((x[:, None] - mu) / sd) ** 2) / (sd * math.sqrt(2 * math.pi)) + 1e-300


def _avant_arriere(x, pi, A, mu, sd):
    T, K = len(x), len(mu)
    B = _densites(x, mu, sd)
    alpha = np.empty((T, K))
    c = np.empty(T)
    a = pi * B[0]
    c[0] = a.sum()
    alpha[0] = a / c[0]
    for t in range(1, T):
        a = (alpha[t - 1] @ A) * B[t]
        c[t] = a.sum()
        alpha[t] = a / c[t]
    beta = np.empty((T, K))
    beta[-1] = 1.0
    for t in range(T - 2, -1, -1):
        beta[t] = (A @ (B[t + 1] * beta[t + 1])) / c[t + 1]
    return alpha, beta, c, B


def ajuster_hmm(x: np.ndarray, K: int = 3, iterations: int = 200, essais: int = 4) -> dict[str, Any] | None:
    x = x[np.isfinite(x)]
    if len(x) < 500:
        return None
    meilleur = None
    rng = np.random.default_rng(7)
    for essai in range(essais):
        sd0 = np.std(x) * np.array([0.6, 1.0, 2.2]) * (1 + 0.1 * rng.standard_normal(K))
        mu0 = np.array([0.0005, 0.0, -0.001]) + 0.0002 * rng.standard_normal(K)
        A = np.full((K, K), 0.02 / (K - 1))
        np.fill_diagonal(A, 0.98)
        pi, mu, sd = np.full(K, 1 / K), mu0, np.abs(sd0)
        ll_prec = -np.inf
        for _ in range(iterations):
            alpha, beta, c, B = _avant_arriere(x, pi, A, mu, sd)
            ll = float(np.log(c).sum())
            g = alpha * beta
            g /= g.sum(axis=1, keepdims=True)
            xi = (alpha[:-1, :, None] * A[None] * (B[1:] * beta[1:])[:, None, :]) / c[1:, None, None]
            pi = g[0]
            A = xi.sum(axis=0) / g[:-1].sum(axis=0)[:, None]
            A /= A.sum(axis=1, keepdims=True)
            w = g.sum(axis=0)
            mu = (g * x[:, None]).sum(axis=0) / w
            sd = np.sqrt((g * (x[:, None] - mu) ** 2).sum(axis=0) / w)
            sd = np.maximum(sd, 1e-5)
            if ll - ll_prec < 1e-7:
                break
            ll_prec = ll
        if meilleur is None or ll > meilleur[0]:
            meilleur = (ll, pi, A, mu, sd)
    ll, pi, A, mu, sd = meilleur
    ordre = np.argsort(sd)  # 0 = calme (volatilité la plus faible) … 2 = crise
    A = A[np.ix_(ordre, ordre)]
    mu, sd, pi = mu[ordre], sd[ordre], pi[ordre]
    alpha, _, _, _ = _avant_arriere(x, pi, A, mu, sd)  # probabilités filtrées (causales)
    return {"ll": ll, "A": A, "mu": mu, "sd": sd, "filtre": alpha}


def regimes_marches(series: dict[str, tuple[Any, pd.DataFrame]]) -> dict[str, Any]:
    """Un HMM par marché sur l'indice équipondéré des actions suivies."""
    par_marche: dict[str, list[pd.Series]] = {}
    for t, df in series.values():
        if t.type == "etf" or df is None or len(df) < 300:
            continue
        lr = np.log(df["Close"].astype(float)).diff()
        par_marche.setdefault(t.marche, []).append(lr.clip(-0.25, 0.25).rename(t.identifiant))
    sortie: dict[str, Any] = {}
    for m, l in par_marche.items():
        idx = pd.concat(l, axis=1)
        idx = idx[idx.notna().sum(axis=1) >= max(3, int(0.3 * idx.shape[1]))]
        r = idx.mean(axis=1, skipna=True).dropna().iloc[-2520:]
        fit = ajuster_hmm(r.to_numpy())
        if fit is None:
            continue
        A, f = fit["A"], fit["filtre"]
        etat = int(np.argmax(f[-1]))
        dans_un_mois = f[-1] @ np.linalg.matrix_power(A, 21)
        # Rendement du marché sur le mois suivant selon le régime (classement causal par probabilités filtrées)
        fut = pd.Series(r.to_numpy()[::-1]).rolling(21).sum().to_numpy()[::-1]
        fut = np.concatenate([fut[1:], [np.nan]])
        lab = f.argmax(axis=1)
        stats = []
        for k in range(3):
            sel = (lab == k) & np.isfinite(fut)
            stats.append({
                "etat": ETATS[k], "vol_annuelle_pct": round(float(fit["sd"][k] * math.sqrt(252) * 100), 1),
                "rendement_annuel_pct": round(float(fit["mu"][k] * 252 * 100), 1),
                "duree_moyenne_jours": round(float(1 / max(1e-6, 1 - A[k, k])), 0),
                "part_du_temps_pct": round(float((lab == k).mean() * 100), 1),
                "rendement_mois_suivant_pct": round(float(np.nanmean(fut[sel]) * 100), 2) if sel.sum() > 20 else None,
                "proba_baisse_mois_suivant_pct": round(float((fut[sel] < 0).mean() * 100), 0) if sel.sum() > 20 else None,
            })
        dates = r.index[-520:]
        sortie[m] = {
            "etat": ETATS[etat], "probas": [round(float(v), 3) for v in f[-1]],
            "probas_dans_1_mois": [round(float(v), 3) for v in dans_un_mois],
            "transitions": [[round(float(v), 4) for v in ligne] for ligne in A], "etats": stats,
            "date": str(r.index[-1].date()),
            "histo": {"t0": str(dates[0].date()), "d": [int((d - dates[0]).days) for d in dates],
                      "crise": [round(float(v), 3) for v in f[-520:, 2]],
                      "nerveux": [round(float(v), 3) for v in f[-520:, 1]]},
        }
        log.info("Régime %s : %s (%s)", m, ETATS[etat], ", ".join(f"{ETATS[k]} {f[-1][k]:.0%}" for k in range(3)))
    return sortie


# --------------------------------------------------------------------------------------
# Taux de change (EUR de référence)
# --------------------------------------------------------------------------------------
def charger_changes() -> dict[str, Any] | None:
    import yfinance as yf

    try:
        brut = yf.download(["EURUSD=X", "EURMAD=X", "MAD=X"], period="6y", auto_adjust=True, progress=False,
                           group_by="ticker")
        eurusd = brut["EURUSD=X"]["Close"].dropna()
        eurmad = brut["EURMAD=X"]["Close"].dropna()
        if len(eurmad) < 200:  # repli : EUR/MAD = EUR/USD × USD/MAD
            eurmad = (eurusd * brut["MAD=X"]["Close"]).dropna()
    except Exception as e:  # noqa: BLE001
        log.warning("Taux de change indisponibles : %s", e)
        return None
    df = pd.concat([eurusd.rename("eurusd"), eurmad.rename("eurmad")], axis=1).ffill().dropna()
    if len(df) < 200:
        log.warning("Taux de change incomplets : conversion de devises désactivée")
        return None
    df.index = pd.DatetimeIndex(df.index).tz_localize(None).normalize()
    df = df[~df.index.duplicated(keep="last")]
    t0 = df.index[0]
    return {"t0": str(t0.date()), "d": [int((d - t0).days) for d in df.index],
            "eurusd": [round(float(v), 5) for v in df["eurusd"]], "eurmad": [round(float(v), 4) for v in df["eurmad"]]}


# --------------------------------------------------------------------------------------
# Point d'entrée
# --------------------------------------------------------------------------------------
def _empreinte(r: Any) -> str | None:
    """Identifie les données d'un titre : paramètres GARCH réutilisés seulement si l'historique ancien est le même."""
    if r is None or r.df_complet is None or len(r.df_complet) < 30:
        return None
    c = r.df_complet["Close"].astype(float)
    return f"{c.index[0].date()}|{c.iloc[0]:.6g}|{c.iloc[len(c) // 2]:.6g}"


def _rendements(r: Any) -> pd.Series:
    lr = np.log(r.df_complet["Close"].astype(float)).diff()
    return lr[lr != 0] if r.titre.marche == "MA" and (lr == 0).mean() > 0.4 else lr  # titres très peu échangés


def executer_quant(resultats: list[Any], avec_externe: bool = True, cache: Path | None = None) -> dict[str, Any]:
    """Ajoute r.quant (GARCH) à chaque résultat et renvoie les données globales (régimes, changes).
    Les paramètres sont ré-estimés une fois par jour (en parallèle) puis réutilisés ; le filtre de volatilité,
    lui, est recalculé à chaque exécution avec les derniers cours."""
    from concurrent.futures import ProcessPoolExecutor
    from datetime import date

    series = {r.titre.identifiant: (r.titre, r.df_complet) for r in resultats if r.df_complet is not None}
    params: dict[str, Any] = {}
    if cache is not None and cache.exists():
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
            params = c["params"] if c.get("date") == date.today().isoformat() else {}
            emp = c.get("empreintes", {})
            params = {k: v for k, v in params.items()
                      if k in emp and emp[k] == _empreinte(next((r for r in resultats if r.titre.identifiant == k), None))}
        except Exception:  # noqa: BLE001
            params = {}
    a_estimer = [r for r in resultats if r.df_complet is not None and r.titre.identifiant not in params]
    if a_estimer:
        series_r = [(_rendements(r).dropna().to_numpy(dtype=float)[-FENETRE_GARCH:] * 100) for r in a_estimer]
        try:
            with ProcessPoolExecutor() as ex:
                estim = list(ex.map(_estimer_tache, series_r, chunksize=4))
        except Exception as e:  # noqa: BLE001 — repli séquentiel
            log.debug("Parallélisme indisponible : %s", e)
            estim = [estimer_parametres(x) for x in series_r]
        for r, p in zip(a_estimer, estim):
            params[r.titre.identifiant] = p
        if cache is not None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            emp = {r.titre.identifiant: _empreinte(r) for r in resultats if r.df_complet is not None}
            cache.write_text(json.dumps({"date": date.today().isoformat(), "params": params, "empreintes": emp}),
                             encoding="utf-8")
        log.info("GARCH : %d titre(s) ré-estimé(s)", len(a_estimer))
    n_ok = 0
    for r in resultats:
        r.quant = None
        if r.df_complet is None:
            continue
        lr = _rendements(r)
        p = params.get(r.titre.identifiant)
        g = (ajuster_garch(lr, p) if p else None) or ewma_secours(lr)
        if g:
            g.pop("_params", None)
            g.setdefault("modele", "GJR-GARCH-t")
            g["limite_jour"] = LIMITE_MA if r.titre.marche == "MA" else None
            r.quant = g
            n_ok += 1
    log.info("GARCH : %d titre(s) modélisé(s)", n_ok)
    regimes = {}
    try:
        regimes = regimes_marches(series)
    except Exception as e:  # noqa: BLE001
        log.warning("Régimes de marché indisponibles : %s", e)
    changes = None
    if avec_externe:
        try:
            changes = charger_changes()
        except Exception as e:  # noqa: BLE001
            log.warning("Taux de change indisponibles : %s", e)
    return {"regimes": regimes, "changes": changes}


def ecrire_quant(dossier: Path, resultats: list[Any]) -> None:
    """Un petit fichier par titre (chargé seulement à l'ouverture du simulateur)."""
    q = dossier / "quant"
    q.mkdir(parents=True, exist_ok=True)
    for r in resultats:
        if getattr(r, "quant", None):
            (q / f"{r.titre.identifiant}.json").write_text(json.dumps(r.quant, separators=(",", ":")), encoding="utf-8")
