"""
Univers élargi de Veille Bourse : les sociétés des grands indices européens et américains.

USA    : S&P 500, S&P MidCap 400, Nasdaq-100                         (~1 000 sociétés)
Europe : CAC 40 + SBF 120, DAX + MDAX, FTSE 100, AEX + AMX, IBEX 35, FTSE MIB, SMI + SMIM,
         OMX Stockholm 30, OBX, OMX Copenhague 25, OMX Helsinki 25, BEL 20, PSI, ATX, Euro Stoxx 50 (~700)

Les compositions viennent des tableaux de Wikipédia (mis à jour par la communauté à chaque changement
d'indice), puis chaque ticker est VÉRIFIÉ sur Yahoo Finance : seuls ceux qui renvoient des cours sont gardés.
Le fichier data/univers.csv est reconstruit une fois par mois.
"""
from __future__ import annotations

import io
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests

log = logging.getLogger("veille_bourse.univers")
UA = {"User-Agent": "VeilleBourse/1.0 (outil personnel; https://github.com/djoe555/veille-bourse)"}
WIKI = "https://{lang}.wikipedia.org/wiki/"
REFRESH_JOURS = 30

# (indice, page Wikipédia, marché, suffixe Yahoo par défaut, pays, nombre minimal de lignes attendu)
SOURCES = [
    ("S&P 500", "List_of_S%26P_500_companies", "US", "", "États-Unis", 400),
    ("S&P MidCap 400", "List_of_S%26P_400_companies", "US", "", "États-Unis", 300),
    ("CAC 40", "CAC_40", "EU", ".PA", "France", 35),
    ("SBF 120", "fr:SBF_120", "EU", ".PA", "France", 80),
    ("CAC Mid 60", "fr:CAC_Mid_60", "EU", ".PA", "France", 40),
    ("DAX", "DAX", "EU", ".DE", "Allemagne", 35),
    ("MDAX", "MDAX", "EU", ".DE", "Allemagne", 40),
    ("FTSE 100", "FTSE_100_Index", "EU", ".L", "Royaume-Uni", 90),
    ("AEX", "AEX_index", "EU", ".AS", "Pays-Bas", 20),
    ("AMX", "AMX_index", "EU", ".AS", "Pays-Bas", 15),
    ("IBEX 35", "IBEX_35", "EU", ".MC", "Espagne", 30),
    ("FTSE MIB", "FTSE_MIB", "EU", ".MI", "Italie", 35),
    ("SMI", "Swiss_Market_Index", "EU", ".SW", "Suisse", 18),
    ("SMIM", "SMIM", "EU", ".SW", "Suisse", 20),
    ("OMX Stockholm 30", "OMX_Stockholm_30", "EU", ".ST", "Suède", 25),
    ("OBX", "OBX_Index", "EU", ".OL", "Norvège", 20),
    ("OMX Copenhague 25", "OMX_Copenhagen_25", "EU", ".CO", "Danemark", 20),
    ("OMX Helsinki 25", "OMX_Helsinki_25", "EU", ".HE", "Finlande", 20),
    ("BEL 20", "BEL_20", "EU", ".BR", "Belgique", 15),
    ("PSI", "PSI-20", "EU", ".LS", "Portugal", 10),
    ("ATX", "de:Austrian_Traded_Index", "EU", ".VI", "Autriche", 15),
    ("Euro Stoxx 50", "EURO_STOXX_50", "EU", "", "Zone euro", 45),
]
SUFFIXES = {".PA": ("EUR", "France"), ".DE": ("EUR", "Allemagne"), ".F": ("EUR", "Allemagne"),
            ".AS": ("EUR", "Pays-Bas"), ".MC": ("EUR", "Espagne"), ".MI": ("EUR", "Italie"),
            ".BR": ("EUR", "Belgique"), ".LS": ("EUR", "Portugal"), ".VI": ("EUR", "Autriche"),
            ".HE": ("EUR", "Finlande"), ".IR": ("EUR", "Irlande"), ".L": ("GBp", "Royaume-Uni"),
            ".SW": ("CHF", "Suisse"), ".ST": ("SEK", "Suède"), ".OL": ("NOK", "Norvège"),
            ".CO": ("DKK", "Danemark"), ".WA": ("PLN", "Pologne")}

# Secteurs GICS / ICB / Yahoo -> libellés de l'appli (premier motif trouvé)
SECTEURS = [
    (r"semiconductor", "Semi-conducteurs"),
    (r"uranium|nuclear", "Nucléaire & uranium"),
    (r"bank|insur|financ|capital market|asset manag|brokerage|exchange|credit|reinsur|lending|payment", "Banques & assurance"),
    (r"software|information tech|technology|it services|internet|interactive media|computer|electronic equip|tech hardware|data process", "Tech & logiciels"),
    (r"telecom|wireless|communication serv|diversified telecom|cable", "Télécoms"),
    (r"oil|gas|energy equipment|petroleum|coal|integrated energy|exploration|refin", "Pétrole & gaz"),
    (r"utilit|electric|renewable|power|water", "Électricité & renouvelables"),
    (r"pharma|biotech|health|medical|life science|diagnost", "Santé"),
    (r"automobile|auto parts|automotive|car |tires|motor", "Automobile"),
    (r"aerospace|defen[cs]e|industrial|machinery|construction & eng|electrical equip|transport|airline|logistic|railroad|marine|trucking|building products|commercial serv|professional serv|conglomerate|engineering", "Industrie, défense & transport"),
    (r"real estate|reit|homebuild|construction|building|property", "Immobilier & BTP"),
    (r"chemical|material|metal|mining|steel|gold|silver|alumin|paper|forest|packaging|containers|cement", "Matériaux & mines"),
    (r"consumer|retail|food|beverage|tobacco|household|personal|apparel|luxury|textile|hotel|restaurant|leisure|media|entertainment|gaming|travel|staples|discretionary|distribut|broadcast|publishing|education", "Luxe & consommation"),
]


def secteur_fr(*textes: str | None) -> str:
    t = " ".join(x for x in textes if x).lower()
    for motif, lib in SECTEURS:
        if re.search(motif, t):
            return lib
    return "Autre"


def _page(nom: str) -> list[pd.DataFrame]:
    lang, _, nom = nom.rpartition(":") if re.match(r"^[a-z]{2}:", nom) else ("en", "", nom)
    r = requests.get(WIKI.format(lang=lang) + nom, headers=UA, timeout=30)
    r.raise_for_status()
    return pd.read_html(io.StringIO(r.text))


def _col(df: pd.DataFrame, motif: str) -> str | None:
    for c in df.columns:
        lib = " ".join(map(str, c)) if isinstance(c, tuple) else str(c)
        if re.search(motif, lib, re.I):
            return c
    return None


def _ticker_yahoo(brut: str, suffixe: str, marche: str = "US") -> str | None:
    s = str(brut).strip().upper()
    s = re.sub(r"\[.*?\]|\(.*?\)", "", s).strip()
    s = re.sub(r"^(XETRA|NYSE|NASDAQ|EURONEXT|LSE|BME|BIT|SIX|OMX|FWB|ETR|EPA|AMS|BRU|LIS|VIE|HEL|STO|OSL|CPH)\s*[:\s]\s*", "", s)
    mots = s.split()
    if len(mots) >= 2 and re.fullmatch(r"[A-Z]", mots[1]):  # « NOVO B » -> « NOVO-B » (classes d'actions nordiques)
        s = mots[0] + "-" + mots[1]
    else:
        s = mots[0] if mots else ""
    if not s or s in {"NAN", "—", "-"} or len(s) > 14:
        return None
    for suf in SUFFIXES:
        if s.endswith(suf.upper()):
            return s[: -len(suf)].replace(".", "-") + suf
    if not suffixe:
        if marche != "US":  # Europe sans place de cotation identifiable : on ne devine pas (risque d'homonyme US)
            return None
        return s.replace(".", "-")  # USA : BRK.B -> BRK-B
    return s.replace(".", "-").replace("/", "-") + suffixe


EXCHANGES = {".PA": {"PAR", "ENX"}, ".DE": {"GER", "FRA", "XETRA", "ETR"}, ".AS": {"AMS"}, ".MC": {"MCE"},
             ".MI": {"MIL"}, ".BR": {"BRU"}, ".LS": {"LIS"}, ".VI": {"VIE"}, ".HE": {"HEL"}, ".L": {"LSE"},
             ".SW": {"EBS", "VTX"}, ".ST": {"STO"}, ".OL": {"OSL"}, ".CO": {"CPH"}}


def chercher_ticker(nom: str, suffixe: str) -> str | None:
    """Ticker Yahoo d'une société à partir de son nom (pages qui ne donnent pas les codes)."""
    import yfinance as yf

    try:
        quotes = yf.Search(nom, max_results=8, news_count=0).quotes
    except Exception:  # noqa: BLE001
        return None
    for q in quotes:
        sym = str(q.get("symbol", ""))
        if q.get("quoteType") == "EQUITY" and (sym.endswith(suffixe) or q.get("exchange") in EXCHANGES.get(suffixe, ())):
            return sym if sym.endswith(suffixe) else None
    return None


def _entetes(df: pd.DataFrame) -> pd.DataFrame:
    """Si les en-têtes ont été lus comme une ligne de données, on les remonte."""
    if all(isinstance(c, int) for c in df.columns) and len(df) > 2:
        df = df.copy()
        df.columns = [str(x) for x in df.iloc[0]]
        df = df.iloc[1:]
    return df


def _col_tickers(df: pd.DataFrame, c_nom: Any) -> Any:
    """Colonne dont les valeurs ressemblent à des tickers (courtes, majuscules)."""
    meilleure, score = None, 0.0
    for c in df.columns:
        if c == c_nom:
            continue
        v = df[c].astype(str).str.strip()
        part = v.str.fullmatch(r"[A-Z0-9][A-Z0-9.\- ]{0,9}").mean()
        if part > max(score, 0.8):
            meilleure, score = c, part
    return meilleure


def noms_en_liste(page: str) -> list[str]:
    """Composition donnée sous forme de liste à puces (ex. SBF 120 sur Wikipédia en français)."""
    from bs4 import BeautifulSoup

    lang, _, nom = page.rpartition(":") if re.match(r"^[a-z]{2}:", page) else ("en", "", page)
    api = f"https://{lang}.wikipedia.org/w/api.php"
    sections = requests.get(api, headers=UA, timeout=30, params={"action": "parse", "page": nom, "prop": "sections",
                                                                  "format": "json"}).json()["parse"]["sections"]
    sec = next((x["index"] for x in sections if re.search(r"composition|constituents|composants|valeurs|sociétés",
                                                            x["line"], re.I)), None)
    if sec is None:
        return []
    html = requests.get(api, headers=UA, timeout=30, params={"action": "parse", "page": nom, "section": sec,
                                                             "prop": "text", "format": "json"}).json()["parse"]["text"]["*"]
    soup = BeautifulSoup(html, "lxml")
    noms = []
    for li in soup.select("li"):
        a = li.find("a")
        if a and a.get("title") and not a.get("title", "").startswith(("Fichier", "File", "Aide")):
            noms.append(a.get_text(strip=True) or a["title"])
    return list(dict.fromkeys(n for n in noms if len(n) > 1))


def lire_indice(indice: str, page: str, marche: str, suffixe: str, pays: str, mini: int) -> list[dict[str, Any]]:
    tables = _page(page)
    meilleure: list[dict[str, Any]] = []
    for df in tables:
        df = _entetes(df)
        df = df.loc[:, ~pd.Index([str(c) for c in df.columns]).duplicated()]  # colonnes en double
        cols = " ".join(" ".join(map(str, c)) if isinstance(c, tuple) else str(c) for c in df.columns).lower()
        if re.search(r"removed|retir|sortie", cols):  # tableau des changements de composition
            continue
        if len(df) < mini * 0.6:
            continue
        c_nom = _col(df, r"company|security|name|constituent|issuer|entreprise|société|nom|unternehmen")
        c_tk = _col(df, r"^(ticker|symbol|ticker symbol|epic|code|mnémo)|ticker|symbol|mnémonique|symbole|kürzel|code")
        if c_tk is None or c_tk == c_nom:
            c_tk = _col_tickers(df, c_nom)
        if c_nom is None:
            continue
        if c_tk is None and suffixe:  # noms seuls : recherche du ticker sur Yahoo
            df = df.copy()
            df["_tk"] = [chercher_ticker(re.sub(r"\[.*?\]", "", str(n)).strip(), suffixe) for n in df[c_nom]]
            c_tk = "_tk"
        c_sec = _col(df, r"gics sector|sector|industry|icb|secteur|branche")
        c_sous = _col(df, r"sub-industry|subsector|sub-sector")
        lignes = []
        for _, row in df.iterrows():
            if row[c_tk] is None or str(row[c_tk]) in ("None", "nan"):
                continue
            tk = _ticker_yahoo(row[c_tk], suffixe, marche)
            nom = str(row[c_nom]).strip()
            if not tk or not nom or nom.lower() == "nan":
                continue
            suf = next((s for s in SUFFIXES if tk.endswith(s)), "")
            devise, pays_t = SUFFIXES.get(suf, ("USD" if marche == "US" else "EUR", pays))
            lignes.append({"ticker": tk, "nom": re.sub(r"\[.*?\]", "", nom).strip(), "marche": marche,
                           "devise": devise, "pays": pays_t if suf else pays,
                           "secteur": secteur_fr(str(row[c_sec]) if c_sec is not None else "",
                                                 str(row[c_sous]) if c_sous is not None else ""),
                           "indices": indice})
        if len(lignes) >= mini:  # premier tableau de composition complet
            meilleure = lignes
            break
        if len(lignes) > len(meilleure):
            meilleure = lignes
    if len(meilleure) < mini and suffixe:  # pas de tableau exploitable : liste à puces + recherche Yahoo
        lignes = []
        for nom in noms_en_liste(page):
            tk = chercher_ticker(nom, suffixe)
            if tk:
                devise, pays_t = SUFFIXES[suffixe]
                lignes.append({"ticker": tk, "nom": nom, "marche": marche, "devise": devise, "pays": pays_t,
                               "secteur": "Autre", "indices": indice})
        if len(lignes) > len(meilleure):
            meilleure = list({x["ticker"]: x for x in lignes}.values())
    if len(meilleure) < mini:
        raise ValueError(f"{indice} : seulement {len(meilleure)} lignes lues (attendu ≥ {mini})")
    return meilleure


def valider_yahoo(tickers: list[str]) -> set[str]:
    """Garde les tickers pour lesquels Yahoo renvoie des cours récents."""
    import yfinance as yf

    ok: set[str] = set()
    for i in range(0, len(tickers), 200):
        lot = tickers[i:i + 200]
        try:
            brut = yf.download(lot, period="1mo", auto_adjust=True, progress=False, group_by="ticker", threads=True)
        except Exception as e:  # noqa: BLE001
            log.warning("Validation Yahoo (lot %d) : %s", i // 200, e)
            continue
        for tk in lot:
            try:
                s = brut[tk]["Close"].dropna() if isinstance(brut.columns, pd.MultiIndex) else brut["Close"].dropna()
                if len(s) >= 5:
                    ok.add(tk)
            except KeyError:
                pass
    return ok


def construire_univers(fichier: Path, deja: set[str]) -> pd.DataFrame | None:
    """Reconstruit data/univers.csv (une fois par mois). `deja` = tickers déjà suivis dans config.yaml."""
    if fichier.exists():
        age = (datetime.now() - datetime.fromtimestamp(fichier.stat().st_mtime)).days
        if age < REFRESH_JOURS:
            return pd.read_csv(fichier)
    log.info("Univers : lecture des compositions d'indices…")
    lignes: list[dict[str, Any]] = []
    for src in SOURCES:
        try:
            l = lire_indice(*src)
            lignes += l
            log.info("Univers : %s → %d sociétés", src[0], len(l))
        except Exception as e:  # noqa: BLE001 — un indice illisible ne bloque pas les autres
            log.warning("Univers : %s illisible (%s)", src[0], e)
    if not lignes:
        return pd.read_csv(fichier) if fichier.exists() else None
    df = pd.DataFrame(lignes)
    # un titre présent dans plusieurs indices : une ligne, indices concaténés
    agg = df.groupby("ticker").agg({"nom": "first", "marche": "first", "devise": "first", "pays": "first",
                                    "secteur": lambda s: next((x for x in s if x != "Autre"), "Autre"),
                                    "indices": lambda s: " | ".join(dict.fromkeys(s))}).reset_index()
    candidats = [tk for tk in agg["ticker"] if tk not in deja]
    valides = valider_yahoo(candidats)
    log.info("Univers : %d sociétés lues, %d nouvelles, %d validées sur Yahoo", len(agg), len(candidats), len(valides))
    if len(valides) < 0.5 * len(candidats):  # Yahoo en panne : on garde l'ancien fichier
        log.warning("Univers : trop peu de tickers validés, ancien fichier conservé")
        return pd.read_csv(fichier) if fichier.exists() else None
    # les titres déjà suivis gardent leur ligne de config, mais on note leurs indices
    agg["valide"] = agg["ticker"].isin(valides) | agg["ticker"].isin(deja)
    agg = agg[agg["valide"]].drop(columns="valide").sort_values(["marche", "pays", "nom"])
    fichier.parent.mkdir(parents=True, exist_ok=True)
    agg.to_csv(fichier, index=False)
    return agg
