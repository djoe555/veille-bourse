"""
Profils d'entreprise pour Veille Bourse : qui est l'entreprise, ce qu'elle fait, ses chiffres clés.

Sources (toutes publiques, citées dans l'appli) :
  * Wikipédia en français : résumé + section « Activités » (métiers, produits, filiales) ;
  * Yahoo Finance (Europe, USA, ETF) : secteur, industrie, siège, effectif, dirigeant, site web,
    capitalisation, chiffre d'affaires, marges, rentabilité, dette, et la description officielle (en anglais) ;
  * TradingView (Maroc) : capitalisation, chiffre d'affaires, résultat, effectif, PER, dividende, ROE…

Les profils changent peu : ils sont gardés 30 jours dans data/profils/ et rafraîchis par petits lots
pour rester poli avec les sources.
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("veille_bourse.profils")

UA = {"User-Agent": "VeilleBourse/1.0 (outil personnel; https://github.com/djoe555/veille-bourse)"}
WIKI_API = "https://{lang}.wikipedia.org/w/api.php"
TV_SCAN_MA = "https://scanner.tradingview.com/morocco/scan"
TV_CHAMPS = ["market_cap_basic", "total_revenue", "net_income", "number_of_employees", "price_earnings_ttm",
             "dividend_yield_recent", "return_on_equity", "debt_to_equity", "price_book_fq", "gross_margin",
             "net_margin", "earnings_per_share_basic_ttm", "sector", "industry", "total_shares_outstanding"]
REFRESH_JOURS = 30
PAR_EXECUTION = 150
MOTS_ENTREPRISE = ("entreprise", "société", "groupe", "banque", "compagnie", "holding", "fabricant", "constructeur",
                   "assureur", "assurance", "opérateur", "conglomérat", "laboratoire", "chaîne", "cimentier",
                   "producteur", "distributeur", "éditeur", "firme", "multinationale", "fonds", "exchange-traded",
                   "industriel", "équipementier", "promoteur", "foncière", "transporteur", "concessionnaire", "minière",
                   "pétrolière", "brasseur", "énergéticien", "start-up", "cotée", "coté en bourse")
SECTIONS_ACTIVITE = re.compile(r"activit|métier|produit|marque|filiale|organisation|secteur|services|implantation",
                               re.I)


VIDES = {"sa", "se", "nv", "ag", "plc", "inc", "corp", "corporation", "group", "groupe", "holding", "co", "ltd",
         "the", "maroc", "morocco", "marocaine", "du", "de", "des", "la", "le", "les", "d", "l", "et", "au", "en",
         "societe", "compagnie", "company", "entreprise", "sca", "s", "a"}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\([^)]*\)", " ", s)  # « Colorado (entreprise) » -> « colorado »
    return " ".join(m for m in re.sub(r"[^a-z0-9]+", " ", s).split() if m not in VIDES)


def _proche(nom: str, titre_page: str) -> bool:
    """Les mots distinctifs du nom doivent se retrouver dans le titre de la page (les mots vides sont ignorés)."""
    a, b = set(_norm(nom).split()), set(_norm(titre_page).split())
    if not a or not b:
        return False
    return len(a & b) / len(a) >= 0.6 and len(a & b) / len(b) >= 0.4


def _couper(texte: str, n: int) -> str:
    texte = re.sub(r"\s+", " ", texte).strip()
    if len(texte) <= n:
        return texte
    coupe = texte[:n]
    fin = max(coupe.rfind(". "), coupe.rfind(". "))
    return (coupe[:fin + 1] if fin > n * 0.5 else coupe.rstrip() + "…")


# --------------------------------------------------------------------------------------
# Wikipédia
# --------------------------------------------------------------------------------------
def _wiki(params: dict[str, Any], lang: str = "fr") -> dict[str, Any]:
    r = requests.get(WIKI_API.format(lang=lang), params={**params, "format": "json", "formatversion": 2}, headers=UA, timeout=25)
    r.raise_for_status()
    return r.json()


MOTS_EN = ("company", "bank", "group", "corporation", "manufacturer", "producer", "operator", "insurer", "holding",
           "conglomerate", "firm", "provider", "retailer", "developer", "airline", "laboratory", "brewer", "insurance")


def wikipedia(t: Any) -> dict[str, Any] | None:
    """Article Wikipédia de l'entreprise (français d'abord, anglais en secours) : résumé + activités."""
    if (getattr(t, "wiki", "") or "") == "-":
        return None
    w = _wikipedia(t, "fr")
    if w is None and not getattr(t, "wiki", ""):
        w = _wikipedia(t, "en")
    return w


def _wikipedia(t: Any, lang: str) -> dict[str, Any] | None:
    nom = re.sub(r"\s*\(.*?\)", "", t.nom).strip()
    mots = MOTS_ENTREPRISE if lang == "fr" else MOTS_EN
    candidats: list[str] = []
    if getattr(t, "wiki", ""):
        candidats.append(t.wiki)
    else:
        pays = {"fr": "Maroc", "en": "Morocco"}[lang] if t.marche == "MA" else {"fr": "entreprise", "en": "company"}[lang]
        for q in (f"{nom} {pays}", f'"{nom}"'):
            res = _wiki({"action": "query", "list": "search", "srsearch": q, "srlimit": 6, "srnamespace": 0}, lang)
            for p in res.get("query", {}).get("search", []):
                if p["title"] not in candidats and _proche(nom, p["title"]):
                    candidats.append(p["title"])

        def rang(titre: str) -> int:  # titre identique, puis « (entreprise) », puis le reste
            return (0 if _norm(titre) == _norm(nom) else 2) - (1 if re.search(r"\((entreprise|société|banque|groupe)", titre, re.I) else 0)
        candidats.sort(key=rang)
    for titre in candidats[:4]:
        d = _wiki({"action": "query", "prop": "extracts|description|info", "titles": titre, "redirects": 1,
                   "explaintext": 1, "exsectionformat": "wiki", "inprop": "url"}, lang)
        pages = d.get("query", {}).get("pages", [])
        if not pages or pages[0].get("missing"):
            continue
        p = pages[0]
        texte = p.get("extract") or ""
        desc = (p.get("description") or "").lower()
        intro = texte.split("\n==", 1)[0]
        if "homonymie" in desc or "disambiguation" in desc or "peut désigner" in intro[:300] or "may refer to" in intro[:300]:
            continue
        premiere_phrase = intro.split(". ")[0].lower()
        if not getattr(t, "wiki", "") and not any(m in desc or m in premiere_phrase for m in mots):
            continue
        # sections « Activités », « Métiers »… (niveau 2 ou 3)
        activites = []
        for m in re.finditer(r"\n(={2,3})\s*([^=\n]+?)\s*\1\n(.*?)(?=\n={2,3}[^=]|\Z)", texte, re.S):
            if (SECTIONS_ACTIVITE.search(m.group(2)) or (lang == "en" and re.search(r"operation|business|product|subsidiar|segment", m.group(2), re.I))) and len(m.group(3).strip()) > 80:
                activites.append({"titre": m.group(2).strip(), "texte": _couper(m.group(3), 900)})
            if len(activites) >= 3:
                break
        return {"titre": p.get("title"), "url": p.get("fullurl"), "description_courte": p.get("description"), "langue": lang,
                "resume": _couper(intro, 1400), "activites": activites}
    return None


# --------------------------------------------------------------------------------------
# Yahoo Finance (Europe, USA, ETF)
# --------------------------------------------------------------------------------------
def yahoo(ticker: str) -> dict[str, Any] | None:
    import yfinance as yf

    info = yf.Ticker(ticker).info or {}
    if len(info) < 5:
        return None
    dirigeant = next((o for o in info.get("companyOfficers") or [] if "ceo" in str(o.get("title", "")).lower()),
                     (info.get("companyOfficers") or [None])[0])
    lieu = ", ".join(x for x in (info.get("city"), info.get("country")) if x)
    return {k: v for k, v in {
        "secteur": info.get("sector"), "industrie": info.get("industry"), "siege": lieu or None,
        "effectif": info.get("fullTimeEmployees"), "site": info.get("website"),
        "dirigeant": (f"{dirigeant.get('name')} ({dirigeant.get('title')})" if dirigeant else None),
        "resume_en": _couper(info.get("longBusinessSummary") or "", 1500) or None,
        "capitalisation": info.get("marketCap"), "chiffre_affaires": info.get("totalRevenue"),
        "ebitda": info.get("ebitda"), "resultat_net": info.get("netIncomeToCommon"),
        "marge_nette": info.get("profitMargins"), "marge_operationnelle": info.get("operatingMargins"),
        "croissance_ca": info.get("revenueGrowth"), "croissance_bpa": info.get("earningsGrowth"),
        "roe": info.get("returnOnEquity"),
        "cours_ref": info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose"),
        "objectif": info.get("targetMeanPrice"), "recommandation": info.get("recommendationKey"),
        "nb_analystes": info.get("numberOfAnalystOpinions"),
        "dette_fp": (info["debtToEquity"] / 100 if info.get("debtToEquity") is not None else None),  # Yahoo : en %
        "per": info.get("trailingPE"), "per_prev": info.get("forwardPE"),
        "rendement_div": info.get("trailingAnnualDividendYield"),  # toujours une fraction (0,03 = 3 %)
        "beta": info.get("beta"),
        "devise_comptes": info.get("financialCurrency"),
        # ETF
        "categorie": info.get("category"), "gestionnaire": info.get("fundFamily"),
        "encours": info.get("totalAssets"),
        "frais": (info["netExpenseRatio"] if info.get("netExpenseRatio") is not None  # déjà en %
                  else info["annualReportExpenseRatio"] * 100 if info.get("annualReportExpenseRatio") is not None else None),
        "creation": info.get("fundInceptionDate"),
    }.items() if v not in (None, "", [], {})}


# --------------------------------------------------------------------------------------
# TradingView (Maroc) — un seul appel pour toutes les sociétés
# --------------------------------------------------------------------------------------
def tradingview_ma(codes: list[str]) -> dict[str, dict[str, Any]]:
    champs = list(TV_CHAMPS)
    for _ in range(len(TV_CHAMPS)):
        r = requests.post(TV_SCAN_MA, timeout=30, headers={
            "User-Agent": "Mozilla/5.0", "Origin": "https://www.tradingview.com", "Referer": "https://www.tradingview.com/"},
            json={"symbols": {"tickers": [f"CSEMA:{c}" for c in codes], "query": {"types": []}}, "columns": champs})
        if r.status_code == 400:  # champ inconnu : on le retire et on réessaie
            m = re.search(r"[Uu]nknown field \"?([\w.\[\]|]+)", r.text)
            if m and m.group(1) in champs:
                champs.remove(m.group(1))
                continue
        r.raise_for_status()
        sortie = {}
        for ligne in r.json().get("data") or []:
            v = dict(zip(champs, ligne.get("d") or []))
            sortie[str(ligne.get("s", "")).split(":")[-1].upper()] = {
                k: v.get(c) for k, c in {
                    "capitalisation": "market_cap_basic", "chiffre_affaires": "total_revenue",
                    "resultat_net": "net_income", "effectif": "number_of_employees", "per": "price_earnings_ttm",
                    "rendement_div_pct": "dividend_yield_recent", "roe_pct": "return_on_equity",
                    "dette_fp": "debt_to_equity", "pbr": "price_book_fq", "marge_brute_pct": "gross_margin",
                    "marge_nette_pct": "net_margin", "bpa": "earnings_per_share_basic_ttm",
                    "secteur_en": "sector", "industrie_en": "industry", "actions": "total_shares_outstanding",
                }.items() if v.get(c) is not None}
        return sortie
    return {}


# --------------------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------------------
def mettre_a_jour_profils(titres: list[Any], base: Path) -> None:
    dossier = base / "profils"
    dossier.mkdir(parents=True, exist_ok=True)
    maintenant = datetime.now()

    def age(t: Any) -> float:
        f = dossier / f"{t.identifiant}.json"
        if not f.exists():
            return 9999
        if t.ticker and t.type == "action":  # ancien profil sans les données de fondamentaux : à refaire
            try:
                if "cours_ref" not in (json.loads(f.read_text(encoding="utf-8")).get("yahoo") or {"cours_ref": 1}):
                    return 5000
            except Exception:  # noqa: BLE001
                return 9999
        return (maintenant - datetime.fromtimestamp(f.stat().st_mtime)).days

    ages = {t.identifiant: age(t) for t in titres}
    # titres suivis d'abord, puis les plus anciens
    a_faire = sorted([t for t in titres if ages[t.identifiant] >= REFRESH_JOURS],
                     key=lambda t: (getattr(t, "origine", "config") != "config", -ages[t.identifiant]))[:PAR_EXECUTION]
    if not a_faire:
        return
    tv = {}
    codes_ma = [t.code.upper() for t in a_faire if t.marche == "MA" and t.code]
    if codes_ma:
        try:
            tv = tradingview_ma(codes_ma)
        except Exception as e:  # noqa: BLE001
            log.warning("Profils TradingView indisponibles : %s", e)
    n_wiki = n_yahoo = 0
    for k, t in enumerate(a_faire):
        f = dossier / f"{t.identifiant}.json"
        ancien = {}
        if f.exists():
            try:
                ancien = json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                ancien = {}
        p: dict[str, Any] = {"maj": maintenant.date().isoformat()}
        try:
            w = wikipedia(t) if t.type != "etf" else None
            if w:
                p["wikipedia"] = w
                n_wiki += 1
        except Exception as e:  # noqa: BLE001
            log.debug("Wikipédia %s : %s", t.nom, e)
            if ancien.get("wikipedia"):
                p["wikipedia"] = ancien["wikipedia"]
        if t.ticker:
            try:
                y = yahoo(t.ticker)
                if y:
                    p["yahoo"] = y
                    n_yahoo += 1
            except Exception as e:  # noqa: BLE001
                log.debug("Yahoo info %s : %s", t.nom, e)
                if ancien.get("yahoo"):
                    p["yahoo"] = ancien["yahoo"]
            time.sleep(0.4)
        if t.marche == "MA" and t.code and tv.get(t.code.upper()):
            p["tradingview"] = tv[t.code.upper()]
        elif ancien.get("tradingview"):
            p["tradingview"] = ancien["tradingview"]
        f.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")
        if k % 10 == 9:
            time.sleep(1)
    log.info("Profils : %d mis à jour (Wikipédia %d, Yahoo %d, TradingView %d), %d restant(s) à rafraîchir",
             len(a_faire), n_wiki, n_yahoo, len(tv),
             max(0, sum(1 for t in titres if ages[t.identifiant] >= REFRESH_JOURS) - len(a_faire)))


def lire_profil(base: Path | None, ident: str) -> dict[str, Any] | None:
    if base is None:
        return None
    f = base / "profils" / f"{ident}.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    except Exception:  # noqa: BLE001
        return None


def ecrire_profils_site(dossier_site: Path, base: Path | None, resultats: list[Any]) -> int:
    """Copie les profils dans le site (un fichier par titre, chargé à l'ouverture de l'onglet Profil)."""
    if base is None:
        return 0
    q = dossier_site / "profils"
    q.mkdir(parents=True, exist_ok=True)
    n = 0
    for r in resultats:
        p = lire_profil(base, r.titre.identifiant)
        if p:
            (q / f"{r.titre.identifiant}.json").write_text(json.dumps(p, ensure_ascii=False, separators=(",", ":")),
                                                         encoding="utf-8")
            n += 1
    return n
