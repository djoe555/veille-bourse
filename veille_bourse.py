#!/usr/bin/env python3
"""
Veille des plus bas boursiers — alerte e-mail quotidienne.

Pour chaque titre de config.yaml (actions / ETF : Maroc, Europe, USA) :
  1. télécharge l'historique (Yahoo Finance, site officiel de la Bourse de Casablanca (Medias24 en secours), ou CSV local) ;
  2. calcule les plus bas sur 3 mois, 6 mois, 1 an, 2 ans et l'écart avec le cours actuel ;
  3. calcule des indicateurs techniques (MM50/MM200, RSI, Bollinger, volume, volatilité,
     performance relative au marché) et fondamentaux (PER, dividende, dette, croissance) ;
  4. attribue un score sur 10 et un verdict ;
  5. envoie un e-mail HTML avec les alertes et l'explication de chaque indicateur.

Usage :
    python veille_bourse.py                 # analyse + envoi de l'e-mail
    python veille_bourse.py --dry-run       # analyse, écrit rapport.html, n'envoie rien
    python veille_bourse.py --demo          # données fictives (test hors ligne), écrit rapport.html

Variables d'environnement pour l'envoi :
    GMAIL_USER          adresse Gmail expéditrice
    GMAIL_APP_PASSWORD  mot de passe d'application Gmail (16 caractères)

Avertissement : outil d'aide à l'analyse, pas un conseil en investissement.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import re
import os
import smtplib
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests
import yaml

log = logging.getLogger("veille_bourse")

# Périodes analysées : libellé -> nombre de mois
PERIODES: list[tuple[str, int]] = [("3 mois", 3), ("6 mois", 6), ("1 an", 12), ("2 ans", 24)]
# Poids de chaque période dans le score "prix bas" (total = 3 points)
POIDS_PERIODES = {"3 mois": 0.5, "6 mois": 0.5, "1 an": 1.0, "2 ans": 1.0}

ANNEES_HISTORIQUE = 10  # long historique : probabilités sur situations passées comparables
MEDIAS24_API = "https://medias24.com/content/api"
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (veille-bourse)"}


class DonneesIndisponibles(Exception):
    """Levée quand l'historique d'un titre ne peut pas être récupéré."""


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------
@dataclass
class Titre:
    nom: str
    source: str = ""  # yahoo | casablanca | csv (déduit si absent)
    type: str = "action"  # action | etf
    marche: str = "EU"  # MA | EU | US
    devise: str = "EUR"
    secteur: str = "Autre"
    ticker: str | None = None  # Yahoo
    isin: str | None = None  # Casablanca (secours Medias24)
    code: str | None = None  # Casablanca : code valeur (ex. ATW, IAM)
    fichier: str | None = None  # CSV
    # Informations facultatives saisies à la main (ex. notes BMCE Capital Bourse, Attijari…)
    objectif: float | None = None  # objectif de cours des analystes
    recommandation: str | None = None  # ex. Acheter, Accumuler, Conserver, Alléger
    per: float | None = None
    dividende: float | None = None  # rendement en %
    recherche: str | None = None  # nom à chercher dans les actualités (si différent du nom affiché)
    alias: str | None = None  # autres noms possibles dans les titres d'articles, séparés par des virgules
    wiki: str | None = None  # titre exact de l'article Wikipédia (si la recherche automatique se trompe)
    pays: str | None = None
    indices: str | None = None  # indices dont le titre fait partie (« CAC 40 | Euro Stoxx 50 »)
    origine: str = "config"  # config (suivi détaillé) | univers (ajouté depuis les compositions d'indices)

    def __post_init__(self) -> None:
        if not self.source:
            self.source = "yahoo" if self.ticker else "casablanca" if (self.code or self.isin) else "csv"
        self.nom, self.secteur = str(self.nom), str(self.secteur)

    @property
    def identifiant(self) -> str:
        return self.ticker or self.code or self.isin or self.fichier or self.nom


@dataclass
class Config:
    destinataire: str
    marge_pct: float
    envoyer_sans_alerte: bool
    indices: dict[str, dict[str, str]]
    titres: list[Titre]
    dossier: Path = field(default_factory=Path.cwd)
    app_url: str = ""
    univers: bool = False
    portefeuille: list[str] = field(default_factory=list)
    email_top: int = 15


def charger_config(chemin: Path) -> Config:
    with open(chemin, encoding="utf-8") as f:
        brut = yaml.safe_load(f)
    titres = [Titre(**t) for t in brut.get("titres", [])]
    if not titres:
        raise ValueError("Aucun titre dans la configuration.")
    for t in titres:
        if t.source == "yahoo" and not t.ticker:
            raise ValueError(f"{t.nom} : 'ticker' obligatoire pour la source yahoo.")
        if t.source == "casablanca" and not (t.code or t.isin):
            raise ValueError(f"{t.nom} : 'code' (ou 'isin') obligatoire pour la source casablanca.")
        if t.source == "csv" and not t.fichier:
            raise ValueError(f"{t.nom} : 'fichier' obligatoire pour la source csv.")
        if t.source not in {"yahoo", "casablanca", "csv"}:
            raise ValueError(f"{t.nom} : source inconnue '{t.source}'.")
    alertes = brut.get("alertes", {})
    return Config(
        destinataire=brut["email"]["destinataire"],
        marge_pct=float(alertes.get("marge_pct", 3.0)),
        envoyer_sans_alerte=bool(alertes.get("envoyer_recap_sans_alerte", True)),
        indices=brut.get("indices_reference", {}),
        titres=titres,
        dossier=chemin.resolve().parent,
        app_url=str(brut.get("app_url") or ""),
        univers=bool((brut.get("univers") or {}).get("actif", False)),
        portefeuille=[str(x) for x in (brut.get("portefeuille") or [])],
        email_top=int((brut.get("email") or {}).get("top_alertes", 15)),
    )


# --------------------------------------------------------------------------------------
# Chargement des données
# --------------------------------------------------------------------------------------
_CLES_DATE = ("date", "seance", "séance", "labels", "label", "jour")
_CLES_CLOSE = ("close", "value", "cours", "dernier", "cloture", "clôture", "last")
_CLES_LOW = ("low", "min", "plusbas", "plus bas", "bas")
_CLES_HIGH = ("high", "max", "plushaut", "plus haut", "haut")
_CLES_VOLUME = ("volume", "quantite", "quantité", "qte")


def _nombre(serie: pd.Series) -> pd.Series:
    if pd.api.types.is_numeric_dtype(serie):
        return serie.astype(float)
    nettoye = (
        serie.astype(str)
        .str.replace(" ", "", regex=False)
        .str.replace(" ", "", regex=False)
        .str.replace(",", ".", regex=False)
        .str.replace("%", "", regex=False)
    )
    return pd.to_numeric(nettoye, errors="coerce")


def _dates(serie: pd.Series) -> pd.DatetimeIndex:
    if pd.api.types.is_numeric_dtype(serie):
        unite = "ms" if serie.dropna().abs().max() > 1e11 else "s"
        return pd.DatetimeIndex(pd.to_datetime(serie, unit=unite, errors="coerce"))
    texte = serie.astype(str)
    iso = texte.str.match(r"^\d{4}-\d{2}-\d{2}")
    if iso.all():  # on garde AAAA-MM-JJ : évite les fuseaux mélangés (heure d'été, Ramadan au Maroc)
        return pd.DatetimeIndex(pd.to_datetime(texte.str[:10], format="%Y-%m-%d", errors="coerce"))
    return pd.DatetimeIndex(pd.to_datetime(texte, dayfirst=True, errors="coerce"))


def _trouver(colonnes: list[str], cles: tuple[str, ...]) -> str | None:
    for col in colonnes:
        c = str(col).strip().lower()
        if c in cles:
            return col
    for col in colonnes:
        c = str(col).strip().lower()
        if any(k in c for k in cles):
            return col
    return None


def _mapper_colonnes(df: pd.DataFrame) -> pd.DataFrame:
    """Transforme un tableau brut (colonnes aux noms variés) en OHLCV standard."""
    cols = list(df.columns)
    c_date = _trouver(cols, _CLES_DATE)
    c_close = _trouver([c for c in cols if c != c_date], _CLES_CLOSE)
    if c_date is None or c_close is None:
        raise DonneesIndisponibles(f"Colonnes date/cours introuvables : {cols}")
    reste = [c for c in cols if c not in (c_date, c_close)]
    c_low = _trouver(reste, _CLES_LOW)
    c_high = _trouver([c for c in reste if c != c_low], _CLES_HIGH)
    c_vol = _trouver([c for c in reste if c not in (c_low, c_high)], _CLES_VOLUME)

    out = pd.DataFrame(index=_dates(df[c_date]))
    out["Close"] = _nombre(df[c_close]).to_numpy()
    out["Low"] = _nombre(df[c_low]).to_numpy() if c_low else out["Close"]
    out["High"] = _nombre(df[c_high]).to_numpy() if c_high else out["Close"]
    out["Volume"] = _nombre(df[c_vol]).to_numpy() if c_vol else np.nan
    return out


def normaliser(df: pd.DataFrame, mini: int = 30) -> pd.DataFrame:
    df = df.copy()
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    df.index = idx.normalize()
    for col in ("Low", "High"):
        if col not in df:
            df[col] = df["Close"]
    if "Volume" not in df:
        df["Volume"] = np.nan
    df = df[["Close", "Low", "High", "Volume"]]
    df = df[df.index.notna()].dropna(subset=["Close"])
    df = df[df["Close"] > 0]
    # Plus bas / plus haut manquants ou incohérents -> on prend la clôture
    df["Low"] = df["Low"].where((df["Low"] > 0) & (df["Low"] <= df["Close"]), df["Close"])
    df["High"] = df["High"].where(df["High"] >= df["Close"], df["Close"])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    if len(df) < mini:
        raise DonneesIndisponibles(f"Historique trop court ({len(df)} séances).")
    return df


def charger_yahoo(ticker: str) -> pd.DataFrame:
    import yfinance as yf

    df = yf.Ticker(ticker).history(period=f"{ANNEES_HISTORIQUE}y", auto_adjust=False, actions=False)
    if df is None or df.empty:
        raise DonneesIndisponibles(f"Yahoo Finance ne renvoie rien pour {ticker}.")
    return normaliser(df)


def _telecharger(tickers: list[str], periode: str, lot: int) -> dict[str, pd.DataFrame]:
    import time

    import yfinance as yf

    resultat: dict[str, pd.DataFrame] = {}
    for i in range(0, len(tickers), lot):
        morceau = tickers[i:i + lot]
        try:
            brut = yf.download(morceau, period=periode, auto_adjust=False, actions=False,
                               group_by="ticker", threads=True, progress=False)
        except Exception as e:  # noqa: BLE001
            log.warning("Yahoo (%s, lot %d) : %s", periode, i // lot, e)
            continue
        if brut is None or brut.empty:
            continue
        for t in morceau:
            try:
                df = brut[t] if isinstance(brut.columns, pd.MultiIndex) else brut
                df = df.dropna(how="all")
                if not df.empty:
                    resultat[t] = normaliser(df, mini=1)
            except (KeyError, DonneesIndisponibles) as e:
                log.debug("Groupé : %s absent (%s)", t, e)
        if len(tickers) > lot:
            time.sleep(1.0)  # politesse envers Yahoo
    return resultat


def precharger_yahoo(tickers: list[str], cache: Path | None = None) -> dict[str, pd.DataFrame]:
    """Historique de tous les tickers Yahoo. Avec un cache (fichier parquet), seules les dernières séances sont
    téléchargées à chaque passage ; l'historique complet n'est demandé que pour les nouveaux titres ou après un
    ajustement (division d'action…) détecté par comparaison des cours communs."""
    if not tickers:
        return {}
    hist: dict[str, pd.DataFrame] = {}
    if cache is not None and cache.exists():
        try:
            long = pd.read_parquet(cache)
            for tk, g in long.groupby("ticker", sort=False):
                hist[str(tk)] = g.drop(columns="ticker").set_index("date").sort_index()
        except Exception as e:  # noqa: BLE001
            log.warning("Cache d'historique illisible (%s) : téléchargement complet", e)
    aujourd_hui = pd.Timestamp.today().normalize()
    recents = [tk for tk in tickers if tk in hist and len(hist[tk]) > 200
               and (aujourd_hui - hist[tk].index[-1]).days <= 12]
    a_completer = [tk for tk in tickers if tk not in set(recents)]
    log.info("Historique Yahoo : %d titres mis à jour par les dernières séances, %d téléchargés en entier",
             len(recents), len(a_completer))
    resultat: dict[str, pd.DataFrame] = {}
    if recents:
        frais = _telecharger(recents, "1mo", 400)
        for tk in recents:
            ancien, neuf = hist[tk], frais.get(tk)
            if neuf is None or neuf.empty:
                resultat[tk] = ancien  # Yahoo n'a rien renvoyé : on garde l'historique connu
                continue
            communs = ancien.index.intersection(neuf.index)
            if len(communs) >= 3 and (neuf.loc[communs, "Close"] / ancien.loc[communs, "Close"] - 1).abs().max() > 0.02:
                a_completer.append(tk)  # cours passés ajustés (division, regroupement…) : on recharge tout
                continue
            resultat[tk] = pd.concat([ancien[ancien.index < neuf.index[0]], neuf])
    if a_completer:
        resultat.update(_telecharger(a_completer, f"{ANNEES_HISTORIQUE}y", 150))
    resultat = {tk: df for tk, df in resultat.items() if len(df) >= 30}
    log.info("%d/%d tickers disponibles", len(resultat), len(tickers))
    if cache is not None and resultat:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            long = pd.concat([df.assign(ticker=tk).rename_axis("date").reset_index() for tk, df in resultat.items()])
            long[["Close", "Low", "High"]] = long[["Close", "Low", "High"]].astype("float32")
            long.to_parquet(cache, index=False)
        except Exception as e:  # noqa: BLE001
            log.warning("Cache d'historique non écrit : %s", e)
    return resultat


def _medias24(params: dict[str, str]) -> pd.DataFrame:
    r = requests.get(MEDIAS24_API, params=params, headers=HTTP_HEADERS, timeout=30)
    r.raise_for_status()
    contenu = json.loads(r.content.decode("utf-8-sig"))
    lignes = contenu.get("result", contenu) if isinstance(contenu, dict) else contenu
    if isinstance(lignes, dict):  # parfois {"result": {"labels": [...], "value": [...]}}
        lignes = pd.DataFrame(lignes).to_dict("records")
    if not lignes:
        raise DonneesIndisponibles("Réponse Medias24 vide.")
    brut = pd.DataFrame(lignes)
    if all(isinstance(c, int) for c in brut.columns):  # liste de listes
        noms = ["Date", "Value", "Min", "Max", "Variation", "Volume"]
        brut.columns = noms[: len(brut.columns)] + [f"c{i}" for i in range(len(brut.columns) - len(noms))]
    return _mapper_colonnes(brut)


# --- Bourse de Casablanca : API publique du site officiel (JSON:API Drupal) ---
CB_SITE = "https://www.casablanca-bourse.com"
CB_HISTO = CB_SITE + "/api/proxy/fr/api/bourse_data/instrument_history"
CB_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"),
    "Accept": "application/vnd.api+json",
    "Accept-Language": "fr-FR,fr;q=0.9",
    "Referer": CB_SITE + "/fr/live-market/marche-actions-listing",
}
_CB_IDS: dict[str, int] | None = None
_CB_HS: str = ""  # renseigné si le site est injoignable pendant cette exécution


_CB_VERIFY: bool | str = True


def _cb_bundle_complet() -> str:
    """Le site n'envoie pas son certificat intermédiaire : on le télécharge à l'adresse indiquée
    dans son propre certificat (champ AIA « CA Issuers ») et on l'ajoute aux autorités de confiance
    habituelles (certifi). La vérification TLS reste complète."""
    import ssl
    import tempfile

    import certifi
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding
    from cryptography.x509.oid import AuthorityInformationAccessOID, ExtensionOID

    def emetteurs(cert: "x509.Certificate") -> list[str]:
        try:
            aia = cert.extensions.get_extension_for_oid(ExtensionOID.AUTHORITY_INFORMATION_ACCESS).value
        except x509.ExtensionNotFound:
            return []
        return [d.access_location.value for d in aia
                if d.access_method == AuthorityInformationAccessOID.CA_ISSUERS]

    from cryptography.hazmat.primitives.serialization import pkcs7

    def lire_certificats(brut: bytes, url: str) -> list["x509.Certificate"]:
        """Accepte les formats publiés par les autorités : DER, PEM, PKCS#7 (.p7c/.p7b)."""
        lecteurs = (
            lambda b: [x509.load_der_x509_certificate(b)],
            lambda b: x509.load_pem_x509_certificates(b),
            lambda b: pkcs7.load_der_pkcs7_certificates(b),
            lambda b: pkcs7.load_pem_pkcs7_certificates(b),
        )
        for lire in lecteurs:
            try:
                certs = lire(brut)
                if certs:
                    return list(certs)
            except Exception:  # noqa: BLE001 — on essaie le format suivant
                continue
        raise DonneesIndisponibles(f"format de certificat inconnu à {url} (début : {brut[:40]!r})")

    feuille = x509.load_pem_x509_certificate(
        ssl.get_server_certificate(("www.casablanca-bourse.com", 443)).encode())
    chaine: list[bytes] = []
    a_traiter = emetteurs(feuille)
    for _ in range(3):  # remonte au plus 3 niveaux d'intermédiaires
        if not a_traiter:
            break
        url = a_traiter[0]
        certs = lire_certificats(requests.get(url, timeout=30).content, url)
        for c in certs:
            chaine.append(c.public_bytes(Encoding.PEM))
        inter = certs[0]
        a_traiter = emetteurs(inter) if inter.issuer != inter.subject else []
    if not chaine:
        raise DonneesIndisponibles("certificat intermédiaire de casablanca-bourse.com introuvable")
    bundle = Path(tempfile.gettempdir()) / "casablanca_bourse_ca.pem"
    bundle.write_bytes(Path(certifi.where()).read_bytes() + b"\n" + b"".join(chaine))
    log.info("Bourse de Casablanca : %d certificat(s) intermédiaire(s) ajouté(s)", len(chaine))
    return str(bundle)


def _cb_get(url: str, params: Any = None, accept_html: bool = False) -> requests.Response:
    global _CB_VERIFY
    headers = dict(CB_HEADERS)
    if accept_html:
        headers["Accept"] = "text/html,application/xhtml+xml"
    try:
        r = requests.get(url, params=params, headers=headers, timeout=40, verify=_CB_VERIFY)
    except requests.exceptions.SSLError:
        if _CB_VERIFY is not True:
            raise
        _CB_VERIFY = _cb_bundle_complet()  # chaîne complétée, vérification toujours active
        r = requests.get(url, params=params, headers=headers, timeout=40, verify=_CB_VERIFY)
    r.raise_for_status()
    return r


def _cb_ids_symboles() -> dict[str, int]:
    """Table code valeur -> identifiant interne du site (calculée une fois par exécution)."""
    global _CB_IDS
    if _CB_IDS is not None:
        return _CB_IDS
    import re

    _CB_IDS = {}
    page = _cb_get(CB_SITE + "/fr", accept_html=True).text
    m = re.search(r'"buildId"\s*:\s*"([^"]+)"', page)
    if not m:
        raise DonneesIndisponibles("buildId introuvable sur casablanca-bourse.com")
    liste = _cb_get(f"{CB_SITE}/_next/data/{m.group(1)}/fr/live-market/marche-actions-listing.json").json()
    for bloc in liste["pageProps"]["node"]["field_vactory_paragraphs"]:
        comp = bloc.get("field_vactory_component", {})
        if comp.get("widget_id") != "bourse_data_listing:marches-actions":
            continue
        donnees = json.loads(comp["widget_data"])["extra_field"]["collection"]["data"]["data"]
        for item in donnees:
            try:
                lien = item["relationships"]["symbol"]["links"]["related"]["href"]
                attr = _cb_get(lien).json()["data"]["attributes"]
                if attr.get("symbol") and attr.get("drupal_internal__id"):
                    _CB_IDS[str(attr["symbol"]).upper()] = int(attr["drupal_internal__id"])
            except Exception as e:  # noqa: BLE001
                log.debug("Instrument ignoré : %s", e)
    log.info("Bourse de Casablanca : %d valeurs référencées", len(_CB_IDS))
    return _CB_IDS


def _cb_historique(chemin_filtre: str, valeur: str, debut: date, fin: date) -> pd.DataFrame:
    lignes: list[dict[str, Any]] = []
    offset, limite = 0, 250
    while True:
        params = [
            ("fields[instrument_history]", "symbol,created,openingPrice,coursCourant,highPrice,lowPrice,"
                                           "cumulTitresEchanges,cumulVolumeEchange,closingPrice"),
            ("sort[date-seance][path]", "created"),
            ("sort[date-seance][direction]", "DESC"),
            ("filter[published]", "1"),
            ("filter[f-titre][condition][path]", chemin_filtre),
            ("filter[f-titre][condition][operator]", "="),
            ("filter[f-titre][condition][value]", valeur),
            ("filter[f-debut][condition][path]", "field_seance_date"),
            ("filter[f-debut][condition][operator]", ">="),
            ("filter[f-debut][condition][value]", debut.isoformat()),
            ("filter[f-fin][condition][path]", "field_seance_date"),
            ("filter[f-fin][condition][operator]", "<="),
            ("filter[f-fin][condition][value]", fin.isoformat()),
            ("page[offset]", str(offset)),
            ("page[limit]", str(limite)),
        ]
        data = _cb_get(CB_HISTO, params=params).json().get("data") or []
        for item in data:
            a = item.get("attributes", {})
            cloture = a.get("closingPrice") or a.get("coursCourant")
            lignes.append({"Date": a.get("created"), "Close": cloture, "Low": a.get("lowPrice"),
                           "High": a.get("highPrice"), "Volume": a.get("cumulTitresEchanges")})
        if len(data) < limite:
            break
        offset += limite
    if not lignes:
        return pd.DataFrame()
    return _mapper_colonnes(pd.DataFrame(lignes))


def charger_bourse_casablanca(code: str) -> pd.DataFrame:
    fin = date.today()
    debut = fin - timedelta(days=365 * ANNEES_HISTORIQUE + 10)
    df = _cb_historique("symbol.symbol", code.upper(), debut, fin)  # filtre direct par code valeur
    if df.empty:
        ident = _cb_ids_symboles().get(code.upper())
        if ident is None:
            raise DonneesIndisponibles(f"Code {code} introuvable sur casablanca-bourse.com")
        df = _cb_historique("symbol.meta.drupal_internal__target_id", str(ident), debut, fin)
    if df.empty:
        raise DonneesIndisponibles(f"Aucun historique pour {code} sur casablanca-bourse.com")
    return normaliser(df)


# --- TradingView (secours Maroc) : valeurs instantanées, sans historique jour par jour ---
TV_SCAN = "https://scanner.tradingview.com/morocco/scan"
TV_COLONNES = ["close", "Low.3M", "High.3M", "Low.6M", "High.6M", "price_52_week_low", "price_52_week_high",
               "RSI", "RSI[1]", "SMA50", "SMA200", "BB.lower", "BB.upper", "volume",
               "average_volume_10d_calc", "Perf.3M"]


TV_WS = "wss://data.tradingview.com/socket.io/websocket"


def _tv_trame(methode: str, params: list[Any]) -> str:
    msg = json.dumps({"m": methode, "p": params}, separators=(",", ":"))
    return f"~m~{len(msg)}~m~{msg}"


def _tv_decouper(brut: str) -> list[str]:
    """Découpe le flux « ~m~longueur~m~contenu » en messages."""
    messages, i = [], 0
    while i < len(brut):
        if not brut.startswith("~m~", i):
            break
        j = brut.index("~m~", i + 3)
        n = int(brut[i + 3:j])
        messages.append(brut[j + 3:j + 3 + n])
        i = j + 3 + n
    return messages


def charger_tradingview_historique(code: str, seances: int = 2600) -> pd.DataFrame:
    """Historique journalier (OHLCV) d'une action de la Bourse de Casablanca via TradingView."""
    import random
    import string
    import time

    import websocket  # paquet websocket-client

    symbole = f"CSEMA:{code.upper()}"
    suffixe = "".join(random.choices(string.ascii_lowercase, k=12))
    session = "cs_" + suffixe
    ws = websocket.create_connection(TV_WS, timeout=20, origin="https://www.tradingview.com",
                                     header=[f"User-Agent: {CB_HEADERS['User-Agent']}"])
    barres: dict[int, list[float]] = {}
    try:
        for methode, params in [
            ("set_auth_token", ["unauthorized_user_token"]),
            ("chart_create_session", [session, ""]),
            ("resolve_symbol", [session, "sds_sym_1",
                                "=" + json.dumps({"symbol": symbole, "adjustment": "splits",
                                                  "session": "regular"}, separators=(",", ":"))]),
            ("create_series", [session, "sds_1", "s1", "sds_sym_1", "1D", seances, ""]),
        ]:
            ws.send(_tv_trame(methode, params))
        fin = time.time() + 25
        termine = False
        while not termine and time.time() < fin:
            brut = ws.recv()
            for m in _tv_decouper(brut):
                if m.startswith("~h~"):  # battement de cœur : on le renvoie
                    ws.send(f"~m~{len(m)}~m~{m}")
                    continue
                try:
                    obj = json.loads(m)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("m") in ("timescale_update", "du"):
                    serie = (obj.get("p") or [None, {}])[1].get("sds_1", {}).get("s", [])
                    for b in serie:
                        v = b.get("v") or []
                        if len(v) >= 5:
                            barres[int(v[0])] = v
                elif obj.get("m") in ("series_completed",):
                    termine = True
                elif obj.get("m") in ("symbol_error", "series_error", "critical_error", "protocol_error"):
                    raise DonneesIndisponibles(f"TradingView : {obj.get('m')} pour {symbole}")
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
    if not barres:
        raise DonneesIndisponibles(f"TradingView : aucun historique pour {symbole}")
    lignes = [{"Date": pd.Timestamp(ts, unit="s").strftime("%Y-%m-%d"), "Close": v[4], "Low": v[3],
               "High": v[2], "Volume": v[5] if len(v) > 5 else None} for ts, v in sorted(barres.items())]
    return normaliser(_mapper_colonnes(pd.DataFrame(lignes)))


def tradingview_instantanes(codes: list[str]) -> dict[str, dict[str, Any]]:
    """Code valeur -> indicateurs du jour (cours, plus bas 3M/6M/52 semaines, RSI, MM, Bollinger…)."""
    corps = {"symbols": {"tickers": [f"CSEMA:{c.upper()}" for c in codes], "query": {"types": []}},
             "columns": TV_COLONNES}
    r = requests.post(TV_SCAN, json=corps, timeout=30, headers={
        "User-Agent": CB_HEADERS["User-Agent"], "Origin": "https://www.tradingview.com",
        "Referer": "https://www.tradingview.com/"})
    r.raise_for_status()
    sortie = {}
    for ligne in r.json().get("data") or []:
        code = str(ligne.get("s", "")).split(":")[-1].upper()
        valeurs = dict(zip(TV_COLONNES, ligne.get("d") or []))
        if code and valeurs.get("close"):
            sortie[code] = valeurs
    return sortie


def charger_medias24(isin: str) -> pd.DataFrame:
    fin = date.today()
    debut = fin - timedelta(days=365 * ANNEES_HISTORIQUE + 10)
    df = _medias24({"method": "getPriceHistory", "ISIN": isin, "format": "json",
                    "from": debut.isoformat(), "to": fin.isoformat()})
    return normaliser(df)


def charger_casablanca(t: "Titre") -> pd.DataFrame:
    """Site officiel de la Bourse de Casablanca, puis Medias24 en secours."""
    global _CB_HS
    raisons = []
    if t.code:
        if _CB_HS:
            raisons.append(f"casablanca-bourse.com : {_CB_HS}")
        else:
            try:
                return charger_bourse_casablanca(t.code)
            except requests.exceptions.ConnectionError as e:  # site injoignable : inutile d'insister
                _CB_HS = f"injoignable ({type(e).__name__})"
                raisons.append(f"casablanca-bourse.com : {_CB_HS}")
            except Exception as e:  # noqa: BLE001
                raisons.append(f"casablanca-bourse.com : {e}")
        try:
            return charger_tradingview_historique(t.code)
        except Exception as e:  # noqa: BLE001
            raisons.append(f"TradingView historique : {e}")
    if t.isin:
        try:
            return charger_medias24(t.isin)
        except Exception as e:  # noqa: BLE001
            raisons.append(f"Medias24 : {e}")
    raise DonneesIndisponibles(" | ".join(raisons) or "aucune source")


def charger_masi() -> pd.DataFrame:
    try:
        df = _medias24({"method": "getMasiHistory", "periode": "10y", "format": "json"})
    except (requests.RequestException, ValueError, KeyError) as e:
        raise DonneesIndisponibles(f"MASI indisponible : {e}") from e
    return normaliser(df)


def charger_csv(chemin: Path) -> pd.DataFrame:
    if not chemin.exists():
        raise DonneesIndisponibles(f"Fichier introuvable : {chemin}")
    brut = pd.read_csv(chemin, sep=None, engine="python", encoding="utf-8-sig")
    return normaliser(_mapper_colonnes(brut))


def charger_historique(t: Titre, dossier: Path) -> pd.DataFrame:
    if t.source == "yahoo":
        return charger_yahoo(t.ticker)  # type: ignore[arg-type]
    if t.source == "casablanca":
        return charger_casablanca(t)
    chemin = Path(t.fichier)  # type: ignore[arg-type]
    return charger_csv(chemin if chemin.is_absolute() else dossier / chemin)


def charger_indice(conf: dict[str, str] | None, dossier: Path) -> pd.DataFrame | None:
    if not conf:
        return None
    try:
        if conf.get("source") == "masi":
            return charger_masi()
        if conf.get("source") == "csv":
            return charger_csv(dossier / conf["fichier"])
        return charger_yahoo(conf["ticker"])
    except Exception as e:  # noqa: BLE001 — l'indice est facultatif
        log.warning("Indice %s indisponible : %s", conf, e)
        return None


def charger_fondamentaux(t: Titre) -> dict[str, float | None]:
    """Fondamentaux Yahoo (actions uniquement). Valeurs en ratio / pourcentage."""
    if t.type != "action" or t.source != "yahoo":
        return {}
    import time

    import yfinance as yf

    info: dict[str, Any] = {}
    for essai in range(3):
        try:
            info = yf.Ticker(t.ticker).info or {}
            break
        except Exception as e:  # noqa: BLE001 — limite de requêtes Yahoo : on réessaie
            log.debug("Fondamentaux %s, essai %d : %s", t.ticker, essai + 1, e)
            time.sleep(2 * (essai + 1))
    if not info:
        log.warning("Fondamentaux indisponibles pour %s", t.ticker)
        return {}

    def f(cle: str) -> float | None:
        v = info.get(cle)
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    rendement = f("trailingAnnualDividendYield")
    rendement = rendement * 100 if rendement is not None else None
    if rendement is None and (dy := f("dividendYield")) is not None:
        rendement = dy if dy > 1 else dy * 100  # selon la version de yfinance
    dette = f("debtToEquity")
    return {
        "per": f("trailingPE"),
        "per_prev": f("forwardPE"),
        "rendement_pct": rendement,
        "dette_fp": dette / 100 if dette is not None else None,  # Yahoo le donne en %
        "croissance_ca_pct": f("revenueGrowth") * 100 if f("revenueGrowth") is not None else None,
        "croissance_bpa_pct": f("earningsGrowth") * 100 if f("earningsGrowth") is not None else None,
        "marge_nette_pct": f("profitMargins") * 100 if f("profitMargins") is not None else None,
    }


# --------------------------------------------------------------------------------------
# Indicateurs
# --------------------------------------------------------------------------------------
def rsi_wilder(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    perte = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = gain / perte.replace(0, np.nan)
    rsi = 100 - 100 / (1 + rs)
    return rsi.where(perte != 0, 100.0)


def _perf(serie: pd.Series, mois: int) -> float | None:
    fin = serie.index[-1]
    debut = fin - pd.DateOffset(months=mois)
    if serie.index[0] > debut + pd.Timedelta(days=7):
        return None
    ref = serie.asof(debut)
    if ref is None or pd.isna(ref) or ref <= 0:
        return None
    return (serie.iloc[-1] / ref - 1) * 100


@dataclass
class Resultat:
    titre: Titre
    date_cours: date
    cours: float
    periodes: dict[str, dict[str, Any]]
    ind: dict[str, Any]
    fond: dict[str, float | None]
    score: float
    verdict: str
    criteres: list[str]
    drapeaux: list[str]
    lectures: list[str]
    historique: pd.Series | None = None
    df_complet: pd.DataFrame | None = None  # historique complet (base de données, probabilités)
    proba: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    carnet: dict[str, Any] | None = None
    actualites: list[dict[str, Any]] = field(default_factory=list)
    interpretation: dict[str, Any] | None = None
    sentiment: dict[str, Any] | None = None
    impact_actus: dict[str, Any] | None = None
    prevision: dict[str, Any] | None = None
    quant: dict[str, Any] | None = None

    @property
    def periodes_touchees(self) -> list[str]:
        return [p for p, v in self.periodes.items() if v["touche"]]

    @property
    def en_alerte(self) -> bool:
        return bool(self.periodes_touchees)

    @property
    def prioritaire(self) -> bool:
        return all(v["touche"] for v in self.periodes.values() if v["complet"])


VARIATIONS = [("1 jour", None), ("1 semaine", pd.DateOffset(weeks=1)), ("1 mois", pd.DateOffset(months=1)),
              ("3 mois", pd.DateOffset(months=3)), ("6 mois", pd.DateOffset(months=6)),
              ("Depuis le 1er janvier", "ytd"), ("1 an", pd.DateOffset(years=1)),
              ("2 ans", pd.DateOffset(years=2)), ("5 ans", pd.DateOffset(years=5)), ("10 ans", pd.DateOffset(years=10))]


def calculer_variations(close: pd.Series) -> list[dict[str, Any]]:
    """Variation du cours actuel par rapport au cours de clôture de référence de chaque période,
    en devise du titre et en %. La référence est la dernière clôture connue à la date de début."""
    close = close.dropna()
    cours, fin = float(close.iloc[-1]), close.index[-1]
    sortie = []
    for libelle, decalage in VARIATIONS:
        if decalage is None:
            if len(close) < 2:
                continue
            ref_date, ref = close.index[-2], float(close.iloc[-2])
        else:
            debut = pd.Timestamp(year=fin.year - 1, month=12, day=31) if decalage == "ytd" else fin - decalage
            if close.index[0] > debut + pd.Timedelta(days=7):
                continue  # historique trop court pour cette période
            avant = close[close.index <= debut]
            if avant.empty:
                continue
            ref_date, ref = avant.index[-1], float(avant.iloc[-1])
        if ref <= 0:
            continue
        sortie.append({"periode": libelle, "date_ref": ref_date.date(), "ref": ref,
                       "abs": cours - ref, "pct": (cours / ref - 1) * 100})
    return sortie


def calculer_indicateurs(df: pd.DataFrame, indice: pd.DataFrame | None) -> dict[str, Any]:
    close = df["Close"]
    cours = float(close.iloc[-1])
    fin = df.index[-1]

    mm50 = close.rolling(50).mean()
    mm200 = close.rolling(200).mean()
    rsi = rsi_wilder(close)
    mm20 = close.rolling(20).mean()
    ec20 = close.rolling(20).std()
    bb_basse, bb_haute = mm20 - 2 * ec20, mm20 + 2 * ec20
    largeur = (bb_haute - bb_basse).iloc[-1]
    pct_b = float((cours - bb_basse.iloc[-1]) / largeur) if largeur and largeur > 0 else None

    un_an = df[df.index > fin - pd.DateOffset(months=12)]
    plus_haut_1an = float(un_an["High"].max())
    rend = np.log(close).diff().dropna()
    rend_1an = rend[rend.index > fin - pd.DateOffset(months=12)]
    vol = df["Volume"]
    vol_moy = vol.iloc[-21:-1].mean() if vol.notna().sum() > 25 else np.nan

    perf_3m = _perf(close, 3)
    perf_ind_3m = _perf(indice["Close"], 3) if indice is not None and len(indice) > 30 else None

    def last(s: pd.Series) -> float | None:
        v = s.iloc[-1]
        return None if pd.isna(v) else float(v)

    rsi_5j = rsi.iloc[-6] if len(rsi) > 6 else np.nan
    return {
        "mm50": last(mm50),
        "mm200": last(mm200),
        "rsi": last(rsi),
        "rsi_remonte": bool(pd.notna(rsi_5j) and pd.notna(rsi.iloc[-1]) and rsi.iloc[-1] > rsi_5j),
        "pct_b": pct_b,
        "plus_haut_1an": plus_haut_1an,
        "baisse_depuis_haut_pct": (cours / plus_haut_1an - 1) * 100,
        "volatilite_pct": float(rend_1an.std() * math.sqrt(252) * 100) if len(rend_1an) > 20 else None,
        "volume_relatif": float(vol.iloc[-1] / vol_moy) if pd.notna(vol_moy) and vol_moy > 0 else None,
        "perf_3m_pct": perf_3m,
        "perf_indice_3m_pct": perf_ind_3m,
        "perf_relative_3m": (perf_3m - perf_ind_3m) if perf_3m is not None and perf_ind_3m is not None else None,
        "variations": calculer_variations(close),
    }


def calculer_periodes(df: pd.DataFrame, marge_pct: float) -> dict[str, dict[str, Any]]:
    cours = float(df["Close"].iloc[-1])
    fin = df.index[-1]
    res = {}
    for libelle, mois in PERIODES:
        debut = fin - pd.DateOffset(months=mois)
        sous = df[df.index > debut]
        mini = float(sous["Low"].min())
        ecart = (cours / mini - 1) * 100
        res[libelle] = {
            "min": mini,
            "date_min": sous["Low"].idxmin().date(),
            "max": float(sous["High"].max()),
            "ecart_pct": ecart,
            "touche": ecart <= marge_pct,
            "complet": df.index[0] <= debut + pd.Timedelta(days=7),
        }
    return res


def noter(periodes, ind, fond, titre: Titre) -> tuple[float, str, list[str], list[str]]:
    """Score sur 10 + verdict. Renvoie (score, verdict, criteres, drapeaux_rouges)."""
    pts, maxi = 0.0, 0.0
    criteres: list[str] = []
    drapeaux: list[str] = []

    # 1. Prix bas (3 pts)
    for p, poids in POIDS_PERIODES.items():
        maxi += poids
        if periodes[p]["touche"]:
            pts += poids
            criteres.append(f"+{poids:g} plus bas {p} atteint")

    # 2. Survente (2 pts)
    maxi += 2
    rsi = ind["rsi"]
    if rsi is not None:
        if rsi < 30:
            pts += 1.5
            criteres.append("+1.5 RSI < 30 (survendu)")
        elif rsi < 40:
            pts += 0.75
            criteres.append("+0.75 RSI < 40")
    if ind["pct_b"] is not None and ind["pct_b"] < 0:
        pts += 0.5
        criteres.append("+0.5 sous la bande de Bollinger basse")

    # 3. Tendance / retournement (2 pts)
    maxi += 2
    if ind["mm50"] is not None and ind["mm200"] is not None and ind["mm50"] > ind["mm200"]:
        pts += 1
        criteres.append("+1 tendance de fond haussière (MM50 > MM200)")
    if ind["rsi_remonte"]:
        pts += 0.5
        criteres.append("+0.5 RSI en remontée sur 5 jours")
    if ind["volume_relatif"] is not None and ind["volume_relatif"] >= 2 and any(v["touche"] for v in periodes.values()):
        pts += 0.5
        criteres.append("+0.5 gros volume près d'un plus bas (possible capitulation)")

    # 4. Comportement vs marché (1 pt)
    rel = ind["perf_relative_3m"]
    if rel is not None:
        maxi += 1
        if rel > -10:
            pts += 1
            criteres.append("+1 baisse en ligne avec le marché (écart > -10 pts)")
        elif rel > -20:
            pts += 0.5
            criteres.append("+0.5 sous-performe le marché (-10 à -20 pts)")
        else:
            drapeaux.append(f"sous-performe fortement son marché sur 3 mois ({rel:+.1f} pts)")

    # 5. Fondamentaux (2 pts, actions avec données uniquement)
    if fond and any(v is not None for v in fond.values()):
        maxi += 2
        per = fond.get("per")
        if per is not None and 0 < per <= 20:
            pts += 0.5
            criteres.append(f"+0.5 PER raisonnable ({per:.1f})")
        if per is None and fond.get("per_prev") is not None and fond["per_prev"] <= 0:
            drapeaux.append("bénéfices attendus négatifs")
        dfp = fond.get("dette_fp")
        if dfp is not None and dfp < 1:
            pts += 0.5
            criteres.append(f"+0.5 endettement maîtrisé (dette/FP {dfp:.2f})")
        ca = fond.get("croissance_ca_pct")
        if ca is not None and ca > 0:
            pts += 0.5
            criteres.append(f"+0.5 chiffre d'affaires en croissance ({ca:+.1f} %)")
        bpa = fond.get("croissance_bpa_pct")
        if bpa is not None:
            if bpa > 0:
                pts += 0.5
                criteres.append(f"+0.5 bénéfices en croissance ({bpa:+.1f} %)")
            elif bpa < -20:
                drapeaux.append(f"bénéfices en forte baisse ({bpa:+.1f} %)")
        if fond.get("marge_nette_pct") is not None and fond["marge_nette_pct"] < 0:
            drapeaux.append("entreprise en perte (marge nette négative)")
        if dfp is not None and dfp > 2.5:
            drapeaux.append(f"endettement élevé (dette/FP {dfp:.2f})")

    score = round(pts / maxi * 10, 1) if maxi else 0.0
    touche = any(v["touche"] for v in periodes.values())
    if drapeaux and touche:
        verdict = "🔴 Prudence"
    elif touche and score >= 6.5:
        verdict = "🟢 Intéressant"
    elif touche:
        verdict = "🟡 À surveiller"
    else:
        verdict = "⚪ Rien à signaler"
    return score, verdict, criteres, drapeaux


def lire_indicateurs(r: "Resultat") -> list[str]:
    """Phrases d'interprétation en langage simple, propres au titre."""
    ind, fond, out = r.ind, r.fond, []
    p1 = r.periodes["1 an"]
    out.append(
        f"Le cours est à {fmt_pct(p1['ecart_pct'])} de son plus bas sur 1 an "
        f"({fmt_prix(p1['min'], r.titre.devise)}"
        + (f" le {p1['date_min']:%d/%m/%Y}" if p1['date_min'] else "") + ")."
    )
    out.append(f"Il a perdu {fmt_pct(abs(ind['baisse_depuis_haut_pct']), signe=False)} depuis son plus haut sur 1 an."
               if ind["baisse_depuis_haut_pct"] < 0 else "Il est à son plus haut sur 1 an.")
    if ind["mm200"] is not None:
        pos = "au-dessus" if r.cours > ind["mm200"] else "en dessous"
        out.append(f"Il est {pos} de sa moyenne 200 jours : tendance de fond "
                   f"{'haussière' if pos == 'au-dessus' else 'baissière'}.")
    if ind["mm50"] is not None and ind["mm200"] is not None:
        out.append("MM50 au-dessus de la MM200 : la baisse actuelle a lieu dans une tendance longue positive."
                   if ind["mm50"] > ind["mm200"] else
                   "MM50 sous la MM200 : la tendance longue reste négative, attendre des signes de reprise.")
    if ind["rsi"] is not None:
        rsi = ind["rsi"]
        etat = ("survendu (baisse rapide, rebond technique possible)" if rsi < 30 else
                "faible" if rsi < 45 else "neutre" if rsi <= 55 else
                "fort" if rsi < 70 else "suracheté : forte hausse récente")
        out.append(f"RSI {rsi:.0f} : {etat}{' (en remontée)' if ind['rsi_remonte'] else ''}.")
    if ind["pct_b"] is not None and ind["pct_b"] < 0:
        out.append("Le cours est sous la bande de Bollinger basse : anormalement bas par rapport aux 20 derniers jours.")
    if ind["volume_relatif"] is not None and ind["volume_relatif"] >= 2:
        out.append(f"Volume du jour = {fmt_num(ind['volume_relatif'])}× la moyenne : forte activité.")
    if ind["perf_relative_3m"] is not None:
        rel = ind["perf_relative_3m"]
        out.append(f"Sur 3 mois : {fmt_pct(ind['perf_3m_pct'])} contre {fmt_pct(ind['perf_indice_3m_pct'])} pour le marché "
                   f"({'baisse propre au titre' if rel < -10 else 'mouvement proche du marché'}).")
    if fond.get("per") is not None:
        out.append(f"PER {fmt_num(fond['per'])} : " + ("bon marché" if fond["per"] < 12 else
                   "raisonnable" if fond["per"] <= 20 else "cher") + " (à comparer à son secteur).")
    return out


def analyser(t: Titre, df: pd.DataFrame, indice: pd.DataFrame | None,
             fond: dict[str, float | None], marge_pct: float) -> Resultat:
    periodes = calculer_periodes(df, marge_pct)
    ind = calculer_indicateurs(df, indice)
    score, verdict, criteres, drapeaux = noter(periodes, ind, fond, t)
    r = Resultat(t, df.index[-1].date(), float(df["Close"].iloc[-1]), periodes, ind, fond,
                 score, verdict, criteres, drapeaux, [])
    r.lectures = lire_indicateurs(r)
    r.historique = df["Close"][df.index > df.index[-1] - pd.DateOffset(months=60)]  # 5 ans pour les graphiques
    r.df_complet = df
    return r


def analyser_instantane(t: Titre, d: dict[str, Any], marge_pct: float) -> Resultat:
    """Analyse à partir des valeurs instantanées TradingView (pas d'historique jour par jour).
    Le plus bas « 2 ans » n'existe pas dans cette source : on reprend celui sur 52 semaines,
    marqué comme historique partiel."""
    def f(cle: str) -> float | None:
        v = d.get(cle)
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) and v > 0 or cle == "Perf.3M" else None

    cours = f("close")
    if cours is None:
        raise DonneesIndisponibles("cours TradingView absent")
    bornes = {"3 mois": ("Low.3M", "High.3M"), "6 mois": ("Low.6M", "High.6M"),
              "1 an": ("price_52_week_low", "price_52_week_high"),
              "2 ans": ("price_52_week_low", "price_52_week_high")}
    periodes: dict[str, dict[str, Any]] = {}
    for p, (cb, ch) in bornes.items():
        mini = min(f(cb) or cours, cours)
        ecart = (cours / mini - 1) * 100
        periodes[p] = {"min": mini, "date_min": None, "max": max(f(ch) or cours, cours),
                       "ecart_pct": ecart, "touche": ecart <= marge_pct, "complet": p != "2 ans"}
    bb_bas, bb_haut = f("BB.lower"), f("BB.upper")
    haut_1an = periodes["1 an"]["max"]
    rsi, rsi_veille = f("RSI"), f("RSI[1]")
    vol, vol_moy = f("volume"), f("average_volume_10d_calc")
    ind = {
        "mm50": f("SMA50"), "mm200": f("SMA200"), "rsi": rsi,
        "rsi_remonte": bool(rsi is not None and rsi_veille is not None and rsi > rsi_veille),
        "pct_b": (cours - bb_bas) / (bb_haut - bb_bas) if bb_bas and bb_haut and bb_haut > bb_bas else None,
        "plus_haut_1an": haut_1an, "baisse_depuis_haut_pct": (cours / haut_1an - 1) * 100,
        "volatilite_pct": None,
        "volume_relatif": vol / vol_moy if vol and vol_moy else None,
        "perf_3m_pct": d.get("Perf.3M") if isinstance(d.get("Perf.3M"), (int, float)) else None,
        "perf_indice_3m_pct": None, "perf_relative_3m": None, "variations": [],
    }
    score, verdict, criteres, drapeaux = noter(periodes, ind, {}, t)
    r = Resultat(t, date.today(), cours, periodes, ind, {}, score, verdict, criteres, drapeaux, [])
    r.lectures = lire_indicateurs(r) + [
        "Source de secours TradingView : pas de graphique ni de date des plus bas ; "
        "le plus bas « 2 ans » reprend celui sur 52 semaines."]
    return r


# --------------------------------------------------------------------------------------
# Rapport HTML
# --------------------------------------------------------------------------------------
SYMBOLES = {"EUR": "€", "USD": "$", "MAD": "DH", "GBP": "£", "GBp": "p", "CHF": "CHF", "DKK": "DKK", "NOK": "NOK"}


def fmt_prix(v: float | None, devise: str) -> str:
    if v is None:
        return "—"
    s = f"{v:,.2f}".replace(",", " ").replace(".", ",")
    return f"{s} {SYMBOLES.get(devise, devise)}"


def fmt_pct(v: float | None, signe: bool = True) -> str:
    if v is None:
        return "—"
    return (f"{v:+.1f}" if signe else f"{v:.1f}").replace(".", ",") + " %"


def fmt_num(v: float | None, dec: int = 1) -> str:
    return "—" if v is None else f"{v:.{dec}f}".replace(".", ",")


GLOSSAIRE: list[tuple[str, str]] = [
    ("Cours actuel", "Dernier cours de clôture connu du titre."),
    ("Plus bas 3 mois / 6 mois / 1 an / 2 ans",
     "Prix le plus bas atteint pendant la période (plus bas de séance). L'<b>écart</b> indique de combien le "
     "cours actuel est au-dessus : 0 % = le titre est exactement à son plus bas. Une alerte est déclenchée quand "
     "l'écart est inférieur à la marge choisie. Un plus bas sur 3 mois signale une baisse récente ; "
     "sur 1 ou 2 ans, le prix est historiquement bas."),
    ("Alerte prioritaire", "Le cours est proche de son plus bas sur toutes les périodes à la fois."),
    ("Baisse depuis le plus haut 1 an",
     "Perte entre le sommet des 12 derniers mois et aujourd'hui. Mesure l'ampleur de la correction."),
    ("MM50 / MM200 (moyennes mobiles)",
     "Moyenne des cours de clôture des 50 et 200 dernières séances. Cours au-dessus de la MM200 = tendance de "
     "fond haussière, en dessous = baissière. MM50 au-dessus de la MM200 (« golden cross ») = tendance longue "
     "positive : une baisse dans ce contexte est souvent une correction passagère. L'inverse (« death cross ») "
     "est un signal de faiblesse durable."),
    ("RSI 14 jours",
     "Indice de force relative, de 0 à 100. Compare l'ampleur des hausses et des baisses des 14 dernières séances. "
     "Sous 30 : titre survendu (il a baissé trop vite, rebond technique fréquent mais pas garanti). "
     "Au-dessus de 70 : suracheté. Un RSI qui remonte depuis une zone basse indique que la pression vendeuse faiblit."),
    ("Bollinger %B",
     "Position du cours par rapport aux bandes de Bollinger (moyenne 20 jours ± 2 écarts-types). "
     "0 = sur la bande basse, 1 = sur la bande haute. Sous 0 : le cours est anormalement bas par rapport à "
     "ses variations habituelles."),
    ("Volume relatif",
     "Volume échangé aujourd'hui divisé par la moyenne des 20 dernières séances. Un volume ≥ 2× près d'un plus "
     "bas peut signaler une « capitulation » (ventes paniques), souvent proche d'un point bas."),
    ("Volatilité annualisée",
     "Amplitude habituelle des variations sur un an. Plus elle est élevée, plus le titre est risqué et plus "
     "ses plus bas peuvent être dépassés facilement. Indicatif : < 20 % calme, > 35 % agité."),
    ("Performance relative vs marché (3 mois)",
     "Performance du titre sur 3 mois moins celle de son indice (Euro Stoxx 50, S&P 500, MASI). Si le titre baisse "
     "autant que le marché, c'est un mouvement général. S'il baisse beaucoup plus (écart < -20 pts), le problème "
     "est sans doute propre à l'entreprise."),
    ("PER (Price Earning Ratio)",
     "Cours divisé par le bénéfice par action : nombre d'années de bénéfices que vous payez. Repères : < 12 bon "
     "marché, 12-20 raisonnable, > 20 cher — à comparer au secteur (la tech a souvent un PER élevé). "
     "Un PER absent ou négatif signifie que l'entreprise perd de l'argent."),
    ("Rendement du dividende", "Dividendes versés sur 12 mois divisés par le cours."),
    ("Dette / fonds propres",
     "Dette de l'entreprise rapportée à ses capitaux propres. < 1 : endettement maîtrisé ; > 2,5 : élevé "
     "(plus fragile si les taux montent ou si l'activité ralentit)."),
    ("Marge nette",
     "Bénéfice net divisé par le chiffre d'affaires : ce que l'entreprise garde sur 100 € de ventes. "
     "Négative = l'entreprise perd de l'argent."),
    ("Croissance CA / bénéfices",
     "Évolution du chiffre d'affaires et des bénéfices sur un an. Un titre au plus bas avec des bénéfices en "
     "croissance est plus intéressant qu'un titre dont les bénéfices s'effondrent."),
    ("Score /10",
     "Somme de points sur cinq familles : prix bas (3 pts), survente (2), tendance/retournement (2), "
     "comportement vs marché (1), fondamentaux (2). Si une famille n'est pas disponible (ETF, actions marocaines "
     "sans fondamentaux), le score est ramené sur 10 avec les familles disponibles."),
    ("Probabilités historiques (1, 3, 6 mois)",
     "Pour chaque titre, on cherche dans ses ~10 dernières années les jours où il était dans une situation "
     "semblable à aujourd'hui : même distance à son plus bas sur 1 an (par tranches), RSI proche (± 10 points) et "
     "même tendance longue (MM50 au-dessus ou en dessous de la MM200). On regarde ensuite ce que le cours a fait "
     "1, 3 et 6 mois plus tard. <b>Probabilité de hausse</b> = part des cas où le cours était plus haut. "
     "<b>Gain médian</b> = résultat du cas « du milieu ». <b>Scénario défavorable</b> = résultat des 10 % de cas "
     "les pires. On compare aussi à la probabilité « en temps normal » (tous les jours de l'historique) : si la "
     "situation actuelle ne fait pas mieux que le hasard, ce n'est pas un vrai signal. <b>Épisodes</b> = nombre de "
     "périodes distinctes (des jours qui se suivent comptent pour un seul épisode) : moins de 5, c'est fragile."),
    ("Aide à la décision",
     "Synthèse des arguments pour et contre : probabilités historiques, plus bas atteints, tendance, RSI, "
     "comportement par rapport au marché, valorisation, objectif des analystes si tu l'as saisi, et signaux "
     "d'alarme. <b>Favorable</b> : hausse dans au moins 60 % des cas comparables, mieux qu'en temps normal, gain "
     "médian positif, score ≥ 5 et aucun signal d'alarme. <b>Défavorable</b> : moins de 50 % de hausse, gain médian "
     "négatif ou signal d'alarme. Sinon <b>Neutre</b>. La <b>confiance</b> dépend du nombre d'épisodes comparables "
     "(élevée ≥ 8, moyenne ≥ 5, sinon faible). Le passé ne garantit pas l'avenir."),
    ("Prévision par intelligence artificielle (XGBoost)",
     "Un modèle d'apprentissage automatique (XGBoost, très utilisé par les data scientists en finance) a appris "
     "sur ~10 ans d'historique de TOUS les titres suivis. Il regarde ~45 informations à chaque date : variations "
     "passées, volatilité, moyennes mobiles, RSI, distance aux plus bas/plus hauts, volumes, liquidité, comportement "
     "par rapport au marché, contexte mondial (peur des marchés VIX, taux américains, pétrole, or, euro/dollar, "
     "dollar/dirham, Wall Street, bourses européennes), ton de la presse (nos articles + presse mondiale GDELT). "
     "Il donne une probabilité de hausse et une fourchette (80 % de chances que le cours y termine) à 1 semaine, "
     "1 mois et 3 mois, dessinées sur le graphique. Sa précision est mesurée HONNÊTEMENT sur la dernière année, "
     "qu'il n'a jamais vue pendant son apprentissage (voir « Fiabilité du modèle »). En bourse, 53-56 % de bonnes "
     "directions est déjà un très bon résultat : personne ne prédit le marché à 80 %. Son avis n'entre dans "
     "l'aide à la décision que s'il a battu le hasard sur ce marché."),
    ("Simulateur de trade (GARCH, Monte-Carlo, Kelly)",
     "Le simulateur fabrique 5 000 évolutions possibles du cours, jour après jour. La volatilité est modélisée par un "
     "GJR-GARCH à lois de Student : l'agitation d'un titre varie dans le temps, monte plus fort après une baisse "
     "(effet de levier) et les gros chocs sont plus fréquents qu'une loi normale ne le prévoit. Chaque jour simulé "
     "rejoue un vrai mouvement passé du titre, remis à l'échelle de la volatilité du moment (simulation historique "
     "filtrée). On regarde ensuite, scénario par scénario, si le cours touche d'abord ton objectif, ton stop ou "
     "aucun des deux avant l'échéance (méthode de la « triple barrière »). La taille de position combine le critère "
     "de Kelly (la mise qui maximise la croissance du capital à long terme, prise à moitié par prudence) et la CVaR "
     "(perte moyenne dans les 5 % pires scénarios), plafonnée par la perte maximale que tu acceptes. Elle est "
     "réduite si le marché est nerveux ou en crise."),
    ("Régimes de marché (modèle de Markov caché)",
     "Un marché alterne entre des phases calmes, nerveuses et de crise, qu'on ne voit pas directement. Un modèle de "
     "Markov caché à 3 états, estimé sur 10 ans de l'indice de chaque marché (algorithme de Baum-Welch), devine "
     "dans quelle phase on est, avec une probabilité, sans jamais utiliser le futur. Il estime aussi combien de "
     "temps dure chaque phase et la probabilité de basculer en crise. En crise, l'appli réduit les tailles de "
     "position et conseille de garder des liquidités."),
    ("Portefeuille optimisé (HRP, Black-Litterman)",
     "Pour répartir ton argent entre plusieurs titres : 1) les liens entre titres sont estimés par la covariance de "
     "Ledoit-Wolf, plus fiable que la covariance brute ; 2) la Hierarchical Risk Parity (López de Prado, 2016) "
     "regroupe les titres qui se ressemblent et partage le risque entre les groupes, ce qui évite de tout miser sur "
     "un même secteur ; 3) Black-Litterman part de cette répartition et l'ajuste avec les prévisions de l'IA, "
     "d'autant plus que l'IA a prouvé sa fiabilité sur le marché du titre. Les montants tiennent compte du "
     "change (euro, dollar, dirham) et du régime des marchés."),
    ("Comparaison des années (N, N-1, N-2)",
     "Superpose l'année en cours (N) et les deux précédentes pour voir si le titre a des habitudes saisonnières. "
     "Deux façons d'aligner les jours : « même jour de la semaine » compare le lundi 1er décembre 2026 au lundi "
     "2 décembre 2025 (52 semaines avant), ce qui respecte les jours de bourse et les effets de semaine ; « même "
     "date » compare le 1er au 1er. En « Base 100 », chaque année démarre à 100 au 1er janvier : on compare les "
     "parcours, pas les niveaux de prix. En violet, la prévision de l'IA ; en pointillé gris, le « scénario "
     "saisonnier » : ce que deviendrait le cours d'ici la fin de l'année s'il refaisait le même chemin que l'an "
     "passé et l'année d'avant (moyenne des deux). Ce n'est pas une prévision : une saison ne se répète jamais à "
     "l'identique."),
    ("Chiffres clés de l'entreprise",
     "Capitalisation boursière : ce que vaut toute l'entreprise en bourse (cours × nombre d'actions). Chiffre "
     "d'affaires : total des ventes sur 12 mois. Résultat net : ce qu'il reste comme bénéfice après toutes les "
     "charges et impôts. Marge nette : part du chiffre d'affaires qui devient du bénéfice (10 % = 10 DH gagnés pour "
     "100 DH vendus). ROE : bénéfice rapporté à l'argent des actionnaires (au-dessus de 15 % = très rentable). "
     "Dette / fonds propres : au-dessus de 1, l'entreprise doit plus que ce qu'elle possède en propre (à surveiller, "
     "sauf pour les banques dont c'est le métier). Bêta : 1 = bouge comme le marché, 1,5 = 50 % plus fort, 0,5 = "
     "deux fois moins."),
    ("Actualités",
     "Les articles des 60 derniers jours qui citent l'entreprise dans leur titre, <b>uniquement de sources de presse "
     "économique reconnues</b> (Médias24, L'Economiste, Boursenews, Le360, Les Echos, Reuters, Bloomberg…) ; "
     "les autres sites et les doublons sont écartés. Chaque article est classé par <b>thème</b> (résultats, dette & "
     "notation, crédit bancaire, dividende, opérations, juridique & régulation, direction, risques, analystes…), "
     "avec un <b>ton</b> (🟢 positif, 🔴 négatif, ⚪ neutre) et un <b>impact</b> : « fort » pour les thèmes qui font "
     "bouger un cours (résultats, notation, sanctions, avertissements, avis d'analystes…). Les actualités fortes "
     "des 30 derniers jours entrent dans les arguments pour / contre ; une actualité négative forte de moins de "
     "2 semaines empêche le verdict « Favorable ». "
     "<b>Sentiment de la presse</b> : chaque titre d'article reçoit un score de −1 à +1 (lexique financier "
     "français/anglais, mots forts comptés double, négations prises en compte). L'indice de −100 à +100 en fait la "
     "moyenne sur 30 jours, pondérée par l'impact et la fraîcheur (un article perd la moitié de son poids en "
     "10 jours). Un indice ≤ −30 compte contre, ≥ +30 pour ; ≤ −50 empêche le verdict « Favorable ». "
     "<b>Réaction du cours</b> : variation entre la clôture qui précède la publication et la séance du jour, puis "
     "5 séances après (elle peut aussi refléter le mouvement général du marché). Le classement se fait par "
     "mots-clés : lis toujours le titre."),
    ("Carnet d'ordres (Maroc)",
     "Plusieurs fois par séance, on relève pour chaque action marocaine le <b>meilleur prix acheteur</b> (le plus "
     "haut prix auquel quelqu'un veut acheter) et le <b>meilleur prix vendeur</b> (le plus bas prix auquel quelqu'un "
     "veut vendre). L'<b>écart</b> entre les deux mesure la liquidité : plus il est faible, plus il est facile "
     "d'acheter ou vendre sans perdre. Les moyennes du jour aident à placer un ordre à cours limité réaliste. "
     "Source : TradingView ; seules les meilleures limites sont disponibles, pas toute la profondeur du carnet. "
     "<b>Historique par jour</b> : ✓ = moyenne des relevés réels de la séance ; ≈ = estimation pour les jours sans "
     "relevé (avant la mise en place, ou relevé manqué) : prix moyen ≈ (plus haut + plus bas + clôture) / 3 et écart "
     "acheteur/vendeur estimé par la méthode de Corwin et Schultz à partir des plus hauts et plus bas, lissé sur 21 "
     "séances. La <b>quantité</b> est le nombre réel de titres échangés dans la journée."),
    ("Verdict",
     "🟢 Intéressant : proche d'un plus bas avec un bon score et aucun signal d'alarme. "
     "🟡 À surveiller : proche d'un plus bas mais signaux mitigés (souvent tendance encore baissière). "
     "🔴 Prudence : proche d'un plus bas MAIS signal d'alarme (pertes, bénéfices en chute, dette élevée, "
     "forte sous-performance) — risque de « couteau qui tombe ». ⚪ Rien à signaler : loin de ses plus bas."),
]

CSS = """
body{font-family:Arial,Helvetica,sans-serif;color:#1f2933;background:#f5f7fa;margin:0;padding:16px}
.wrap{max-width:760px;margin:0 auto;background:#fff;border-radius:8px;padding:20px}
h1{font-size:20px;margin:0 0 4px} h2{font-size:17px;margin:24px 0 8px;border-bottom:2px solid #e4e7eb;padding-bottom:4px}
h3{font-size:15px;margin:0 0 6px} .muted{color:#616e7c;font-size:12px}
table{border-collapse:collapse;width:100%;font-size:13px} th,td{padding:6px 8px;border-bottom:1px solid #e4e7eb;text-align:right}
th{background:#f0f4f8;font-weight:600} td:first-child,th:first-child{text-align:left}
.card{border:1px solid #e4e7eb;border-radius:6px;padding:12px;margin:10px 0}
.alerte{border-left:4px solid #d64545}.prio{border-left:4px solid #8b0000;background:#fff5f5}
.ok{color:#1f7a3a;font-weight:600}.ko{color:#c62828;font-weight:600}
ul{margin:6px 0 0 18px;padding:0;font-size:13px} li{margin:2px 0}
.badge{display:inline-block;padding:2px 8px;border-radius:10px;background:#f0f4f8;font-size:12px;margin-left:6px}
dl{font-size:13px} dt{font-weight:600;margin-top:10px} dd{margin:2px 0 0 0;color:#3e4c59}
"""


def _tableau_periodes(r: Resultat) -> str:
    lignes = []
    for p, v in r.periodes.items():
        cls = "ko" if v["touche"] else ""
        partiel = "" if v["complet"] else " <span class='muted'>(historique partiel)</span>"
        date_min = f"{v['date_min']:%d/%m/%Y}" if v["date_min"] else "—"
        lignes.append(
            f"<tr><td>{p}{partiel}</td><td>{fmt_prix(v['min'], r.titre.devise)}</td>"
            f"<td>{date_min}</td><td class='{cls}'>{fmt_pct(v['ecart_pct'])}</td>"
            f"<td>{fmt_prix(v['max'], r.titre.devise)}</td></tr>"
        )
    return ("<table><tr><th>Période</th><th>Plus bas</th><th>Date</th><th>Écart cours/plus bas</th>"
            "<th>Plus haut</th></tr>" + "".join(lignes) + "</table>")


def _tableau_indicateurs(r: Resultat) -> str:
    i, f, d = r.ind, r.fond, r.titre.devise
    rows = [
        ("Baisse depuis plus haut 1 an", fmt_pct(i["baisse_depuis_haut_pct"])),
        ("MM50 / MM200", f"{fmt_prix(i['mm50'], d)} / {fmt_prix(i['mm200'], d)}"),
        ("RSI 14 j", fmt_num(i["rsi"], 0) + (" ↗" if i["rsi_remonte"] else "")),
        ("Bollinger %B", fmt_num(i["pct_b"], 2)),
        ("Volume relatif", (fmt_num(i["volume_relatif"], 1) + "×") if i["volume_relatif"] is not None else "—"),
        ("Volatilité annualisée", fmt_pct(i["volatilite_pct"], signe=False)),
        ("Perf. 3 mois titre / marché", f"{fmt_pct(i['perf_3m_pct'])} / {fmt_pct(i['perf_indice_3m_pct'])}"),
    ]
    if f:
        rows += [
            ("PER (actuel / prévisionnel)", f"{fmt_num(f.get('per'))} / {fmt_num(f.get('per_prev'))}"),
            ("Rendement dividende", fmt_pct(f.get("rendement_pct"), signe=False)),
            ("Dette / fonds propres", fmt_num(f.get("dette_fp"), 2)),
            ("Croissance CA / bénéfices", f"{fmt_pct(f.get('croissance_ca_pct'))} / {fmt_pct(f.get('croissance_bpa_pct'))}"),
            ("Marge nette", fmt_pct(f.get("marge_nette_pct"), signe=False)),
        ]
    return "<table>" + "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in rows) + "</table>"


def _var_jour_html(r: Resultat) -> str:
    v = next((x for x in r.ind.get("variations", []) if x["periode"] == "1 jour"), None)
    if not v:
        return ""
    couleur = "#1f7a3a" if v["pct"] >= 0 else "#c62828"
    signe = "+" if v["abs"] >= 0 else "−"
    return (f" <span style='color:{couleur};font-weight:600'>{signe}{fmt_prix(abs(v['abs']), r.titre.devise)} "
            f"({fmt_pct(v['pct'])})</span>")


def _carte(r: Resultat) -> str:
    cls = "card prio" if r.en_alerte and r.prioritaire else "card alerte" if r.en_alerte else "card"
    prio = "<span class='badge ko'>ALERTE PRIORITAIRE</span>" if r.en_alerte and r.prioritaire else ""
    drap = ("<p class='ko'>⚠️ Signaux d'alarme : " + escape(" ; ".join(r.drapeaux)) + "</p>") if r.drapeaux else ""
    crit = "".join(f"<li>{escape(c)}</li>" for c in r.criteres) or "<li>Aucun critère favorable.</li>"
    lect = "".join(f"<li>{escape(l)}</li>" for l in r.lectures)
    fortes = [a for a in r.actualites if a["impact"] == "fort"][:3]
    actus = ("<p><b>Actualités importantes</b></p><ul>" + "".join(
        f"<li>{'🟢' if a['ton'] > 0 else '🔴' if a['ton'] < 0 else '⚪'} {a['date'][8:10]}/{a['date'][5:7]} · "
        f"{escape(a['source'])} — <a href='{escape(a['lien'])}'>{escape(a['titre'])}</a></li>" for a in fortes)
        + "</ul>") if fortes else ""
    it = r.interpretation
    clair = (f"<p style='font-size:15px'><b>{escape(it['phrase'])}</b></p>"
             f"<p>🛒 <b>Tu n'as pas le titre : {escape(it['achat']['avis'])}.</b> {escape(it['achat']['texte'])}<br>"
             f"💼 <b>Tu l'as déjà : {escape(it['vente']['avis'])}.</b> {escape(it['vente']['texte'])}</p>") if it else ""
    dec = (f"<p><b>Aide à la décision : {escape(r.decision['verdict'])}</b> (confiance {escape(r.decision['confiance'])})"
           + (f" — hausse à 3 mois dans {r.proba['horizons']['3 mois']['proba_hausse'] * 100:.0f} % des cas comparables"
              if r.proba and r.proba.get('horizons', {}).get('3 mois') else "") + "</p>") if r.decision else ""
    return (
        f"<div class='{cls}'><h3>{escape(r.titre.nom)} <span class='muted'>{escape(r.titre.identifiant)} · "
        f"{r.titre.type.upper()} · {r.titre.marche}</span>{prio}</h3>"
        f"<p><b>{fmt_prix(r.cours, r.titre.devise)}</b>{_var_jour_html(r)} <span class='muted'>(cours du {r.date_cours:%d/%m/%Y})</span>"
        f" &nbsp; {r.verdict} <span class='badge'>score {fmt_num(r.score)}/10</span></p>{drap}"
        f"{_tableau_periodes(r)}<p></p>{_tableau_indicateurs(r)}"
        f"{clair}{dec}{actus}<p><b>Lecture</b></p><ul>{lect}</ul>"
        f"<p><b>Détail du score</b></p><ul>{crit}</ul></div>"
    )


def generer_html(resultats: list[Resultat], erreurs: list[tuple[Titre, str]], marge: float,
                 app_url: str = "") -> str:
    ordre = sorted(resultats, key=lambda r: (not r.en_alerte, not r.prioritaire, -r.score))
    alertes = [r for r in ordre if r.en_alerte]
    resume = "".join(
        f"<tr><td>{escape(r.titre.nom)}</td><td>{fmt_prix(r.cours, r.titre.devise)}</td>"
        + "".join(
            f"<td class='{'ko' if r.periodes[p]['touche'] else ''}'>{fmt_pct(r.periodes[p]['ecart_pct'])}</td>"
            for p, _ in PERIODES
        )
        + f"<td>{fmt_num(r.ind['rsi'], 0)}</td><td>{fmt_num(r.score)}</td><td>{r.verdict}</td></tr>"
        for r in ordre if r.en_alerte
    )
    entete = "".join(f"<th>vs plus bas {p}</th>" for p, _ in PERIODES)
    bloc_alertes = (
        "".join(_carte(r) for r in alertes) if alertes
        else "<p>Aucun titre n'est proche de ses plus bas aujourd'hui.</p>"
    )
    lien_app = (f"<p><a href='{escape(app_url)}' style='display:inline-block;background:#1f5fbf;color:#fff;"
                f"padding:10px 16px;border-radius:6px;text-decoration:none'>📱 Ouvrir l'appli : les "
                f"{len(resultats)} titres, filtres par secteur et graphiques</a></p>") if app_url else ""
    bloc_err = ""
    if erreurs:
        bloc_err = "<h2>Titres non analysés</h2><ul>" + "".join(
            f"<li><b>{escape(t.nom)}</b> ({escape(t.identifiant)}) : {escape(msg)}</li>" for t, msg in erreurs
        ) + "</ul>"
    glossaire = "<dl>" + "".join(f"<dt>{a}</dt><dd>{b}</dd>" for a, b in GLOSSAIRE) + "</dl>"
    return f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8"><style>{CSS}</style></head>
<body><div class="wrap">
<h1>📉 Veille des plus bas — {date.today():%d/%m/%Y}</h1>
<p class="muted">{len(alertes)} alerte(s) sur {len(resultats)} titre(s) · marge d'alerte : {fmt_pct(marge, signe=False)}
au-dessus du plus bas</p>
{lien_app}
{"<h2>Résumé des alertes</h2><table><tr><th>Titre</th><th>Cours</th>" + entete + "<th>RSI</th><th>Score</th><th>Verdict</th></tr>" + resume + "</table>" if alertes else ""}
<h2>🔔 Alertes</h2>{bloc_alertes}
{bloc_err}
<h2>📘 Comprendre les indicateurs</h2>{glossaire}
<p class="muted">Outil d'aide à l'analyse fondé sur des données publiques (Yahoo Finance, Medias24) pouvant comporter
des retards ou des erreurs. Ce n'est pas un conseil en investissement : un plus bas peut être suivi d'une nouvelle baisse.</p>
</div></body></html>"""


def generer_texte(resultats: list[Resultat], erreurs: list[tuple[Titre, str]]) -> str:
    lignes = [f"Veille des plus bas — {date.today():%d/%m/%Y}", ""]
    for r in sorted((r for r in resultats if r.en_alerte), key=lambda r: (not r.prioritaire, -r.score)):
        tag = "ALERTE PRIORITAIRE" if r.en_alerte and r.prioritaire else "ALERTE" if r.en_alerte else "-"
        ecarts = ", ".join(f"{p} {fmt_pct(v['ecart_pct'])}" for p, v in r.periodes.items())
        lignes.append(f"[{tag}] {r.titre.nom} {fmt_prix(r.cours, r.titre.devise)} | {ecarts} | "
                      f"score {r.score}/10 {r.verdict}")
    for t, msg in erreurs:
        lignes.append(f"[ERREUR] {t.nom} : {msg}")
    if not any(r.en_alerte for r in resultats):
        lignes.append("Aucun titre n'est proche de ses plus bas aujourd'hui.")
    lignes.append("\nOuvrez la version HTML pour le détail et l'explication des indicateurs.")
    return "\n".join(lignes)


# --------------------------------------------------------------------------------------
# Actualités par entreprise : sources reconnues uniquement, classées par thème et impact
# --------------------------------------------------------------------------------------
GNEWS = "https://news.google.com/rss/search"
JOURS_ACTUALITES = 60

# Sources de presse économique reconnues (domaine -> nom affiché). Les autres sont ignorées.
SOURCES_FIABLES = {
    # Maroc
    "medias24.com": "Médias24", "leseco.ma": "L'Economiste", "leconomiste.com": "L'Economiste",
    "boursenews.ma": "Boursenews", "le360.com": "Le360", "lavieeco.com": "La Vie éco",
    "challenge.ma": "Challenge", "lematin.ma": "Le Matin", "telquel.ma": "TelQuel",
    "h24info.ma": "H24info", "hespress.com": "Hespress", "lopinion.ma": "L'Opinion",
    "aujourdhui.ma": "Aujourd'hui le Maroc", "financenews.press.ma": "Finances News",
    "ecoactu.ma": "EcoActu", "mapexpress.ma": "MAP", "mapnews.ma": "MAP", "ammc.ma": "AMMC",
    "casablanca-bourse.com": "Bourse de Casablanca", "bkam.ma": "Bank Al-Maghrib",
    "lesinspirations.ma": "Les Inspirations ÉCO", "leseco.info": "L'Economiste",
    # France / Europe
    "lesechos.fr": "Les Echos", "investir.lesechos.fr": "Investir", "lefigaro.fr": "Le Figaro",
    "boursorama.com": "Boursorama", "zonebourse.com": "Zonebourse", "bfmtv.com": "BFM",
    "latribune.fr": "La Tribune", "lemonde.fr": "Le Monde", "capital.fr": "Capital", "agefi.fr": "L'Agefi",
    "challenges.fr": "Challenges", "usinenouvelle.com": "L'Usine Nouvelle", "boursier.com": "Boursier.com",
    "abcbourse.com": "ABC Bourse", "cercle-finance.com": "Cercle Finance", "handelsblatt.com": "Handelsblatt",
    "faz.net": "FAZ", "ilsole24ore.com": "Il Sole 24 Ore", "expansion.com": "Expansión",
    "afp.com": "AFP",
    # International / USA
    "reuters.com": "Reuters", "bloomberg.com": "Bloomberg", "ft.com": "Financial Times", "wsj.com": "WSJ",
    "cnbc.com": "CNBC", "marketwatch.com": "MarketWatch", "barrons.com": "Barron's", "apnews.com": "AP",
    "finance.yahoo.com": "Yahoo Finance", "investing.com": "Investing.com", "economist.com": "The Economist",
    "forbes.com": "Forbes", "fortune.com": "Fortune", "businessinsider.com": "Business Insider",
    "nytimes.com": "New York Times", "theguardian.com": "The Guardian", "nasdaq.com": "Nasdaq",
    "investors.com": "Investor's Business Daily", "spglobal.com": "S&P Global", "moodys.com": "Moody's",
    "fitchratings.com": "Fitch Ratings",
}

THEMES: dict[str, list[str]] = {
    "Résultats": ["resultat", "chiffre d'affaires", "benefice", "perte nette", "rnpg", "produit net bancaire",
                  "pnb", "earnings", "revenue", "profit", "quarter", "trimestre", "semestre", "semestriel",
                  "annuel", "guidance", "previsions", "ebitda", "marge", "sales", "deliveries", "ventes",
                  "livraisons", "outlook", "forecast"],
    "Dette & notation": ["dette", "endettement", "emprunt", "obligataire", "obligation", "notation",
                         "note de credit", "moody", "fitch", "s&p global ratings", "credit rating", "bonds",
                         "refinanc", "credit syndique", "levee de fonds", "debt", "leverage"],
    "Crédit bancaire": ["encours de credit", "credits a l'economie", "creances en souffrance", "cout du risque",
                        "creances douteuses", "npl", "provisions", "loan", "lending", "credit immobilier",
                        "credit a la consommation", "taux directeur"],
    "Dividende & capital": ["dividende", "dividend", "rachat d'actions", "buyback", "share repurchase",
                            "augmentation de capital", "split"],
    "Opérations": ["acquisition", "rachete", "rachat de", "fusion", "cession", "merger", "acquire", "takeover",
                   "opa", "ope ", "introduction en bourse", "ipo", "prise de participation", "filiale"],
    "Activité & contrats": ["contrat", "commande", "remporte", "partenariat", "contract", "wins", "deal",
                            "investissement", "usine", "projet", "lancement", "launch", "expansion"],
    "Analystes": ["objectif de cours", "recommandation", "releve son objectif", "abaisse son objectif",
                  "upgrade", "downgrade", "price target", "surponderer", "sous-ponderer", "relevement",
                  "abaissement", "outperform", "underperform", "overweight", "underweight"],
    "Juridique & régulation": ["enquete", "sanction", "amende", "ammc", "amf", "sec ", "plainte", "proces",
                               "tribunal", "condamn", "investigation", "probe", "lawsuit", "fine", "fined", "antitrust",
                               "regulateur", "conseil de la concurrence", "litige", "justice"],
    "Direction": ["pdg", "directeur general", "ceo", "demission", "nomination", "nomme", "resign", "steps down",
                  "appointed", "gouvernance", "president du conseil", "cfo"],
    "Risques": ["cyberattaque", "piratage", "rappel", "recall", "greve", "strike", "incident", "accident",
                "defaut de paiement", "faillite", "bankruptcy", "avertissement", "profit warning",
                "redressement", "suspension de cotation", "suspendu"],
}
MOTS_NEGATIFS = ["baisse", "recul", "chute", "plonge", "deficit", "degrad", "abaisse", "downgrade",
                 "avertissement", "warning", "sanction", "amende", "enquete", "plainte", "proces", "demission",
                 "suspend", "faillite", "defaut", "cyberattaque", "rappel", "greve", "miss", "fall", "drop",
                 "plung", "slump", "sink", "slid", "tumbl", "lawsuit", "probe", "decline", "loss", "weak", "sous-ponderer", "underweight",
                 "underperform", "inquiet", "deterior", "repli", "perte", "degringol", "effondr", "tumble",
                 "cut", "lower", "reduit", "diminu", "abaiss"]
MOTS_POSITIFS = ["hausse", "progress", "croissance", "record", "releve", "upgrade", "amelior", "depasse",
                 "beat", "surg", "jump", "rise", "soar", "climb", "strong", "remporte", "wins", "envol", "solide",
                 "surponderer", "overweight", "outperform", "rebond", "raises", "boost", "tops", "renforce",
                 "accelere", "bondit", "grimpe"]
INDICATEURS_INVERSES = ["creances en souffrance", "cout du risque", "creances douteuses", "endettement",
                        "dette nette", "taux de defaut", "chomage", "provisions pour risques", "non-performing"]
THEMES_FORTS = {"Résultats", "Dette & notation", "Analystes", "Juridique & régulation", "Risques",
                "Direction", "Crédit bancaire"}


def _sans_accents(texte: str) -> str:
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFKD", texte.lower()) if not unicodedata.combining(c))


MOTS_NEG_FORTS = ["effondr", "plonge", "plung", "chute", "degringol", "faillite", "defaut", "avertissement",
                  "profit warning", "sanction", "amende", "fraude", "enquete", "downgrade", "abaisse", "tumbl",
                  "slump", "lawsuit", "probe", "scandale", "suspend", "crash", "plombe", "decroch"]
MOTS_POS_FORTS = ["record", "envol", "bondit", "surg", "soar", "upgrade", "releve", "beat", "depasse", "explose",
                  "flamb", "historique", "triple", "double"]
NEGATIONS = {"pas", "ne", "n", "sans", "not", "no", "aucun", "aucune", "never", "jamais", "ni", "non"}
POIDS_IMPACT = {"fort": 1.0, "moyen": 0.6, "faible": 0.3}


def classer_actualite(titre: str) -> dict[str, Any]:
    """Thèmes, ton, impact et score de sentiment (−1 à +1) d'un titre d'article.

    Lexique financier FR/EN pondéré : mots forts (chute, sanction, record, upgrade…) comptent double,
    une négation proche (« pas », « sans », « not »…) inverse le mot, et les grandeurs « mauvaises quand
    elles montent » (créances en souffrance, endettement…) inversent le sens global.
    """
    t = " " + _sans_accents(titre) + " "
    mots = re.findall(r"[a-z0-9']+", t)

    def present(mot: str) -> bool:  # début de mot : « rise » ne trouve pas « enterprise »
        return re.search(r"(?<![a-z0-9])" + re.escape(mot), t) is not None

    def poids(liste: list[str], forts: list[str]) -> float:
        total = 0.0
        for m in liste:
            for occ in re.finditer(r"(?<![a-z0-9])" + re.escape(m), t):
                avant = re.findall(r"[a-z0-9']+", t[:occ.start()])[-3:]
                signe = -1 if any(a.strip("'") in NEGATIONS for a in avant) else 1
                total += signe * (2.0 if any(m.startswith(f) or f.startswith(m) for f in forts) else 1.0)
        return total

    themes = [nom for nom, mots_th in THEMES.items() if any(present(m) for m in mots_th)]
    brut_pos = poids(MOTS_POSITIFS + [m for m in MOTS_POS_FORTS if m not in MOTS_POSITIFS], MOTS_POS_FORTS)
    brut_neg = poids(MOTS_NEGATIFS + [m for m in MOTS_NEG_FORTS if m not in MOTS_NEGATIFS], MOTS_NEG_FORTS)
    pos = max(brut_pos, 0) + max(-brut_neg, 0)  # une négation transforme un mot négatif en positif
    neg = max(brut_neg, 0) + max(-brut_pos, 0)
    total = pos + neg
    score = ((pos - neg) / total) * min(1.0, total / 2) if total else 0.0
    if any(present(m) for m in INDICATEURS_INVERSES):
        score = -score
    ton = 1 if score >= 0.15 else -1 if score <= -0.15 else 0
    if themes and ton != 0 and any(th in THEMES_FORTS for th in themes):
        impact = "fort"
    elif themes:
        impact = "moyen"
    else:
        impact = "faible"
    del mots
    return {"themes": themes, "ton": ton, "impact": impact, "score": round(score, 2)}


def sentiment_presse(actualites: list[dict[str, Any]], jours: int = 30) -> dict[str, Any] | None:
    """Indice de sentiment −100 (très négatif) à +100 (très positif) sur les 30 derniers jours,
    pondéré par l'impact de chaque article et sa fraîcheur (un article perd la moitié de son poids en 10 jours)."""
    aujourd_hui = date.today()
    num_, den = 0.0, 0.0
    recents, anciens = [], []
    n_pos = n_neg = 0
    for a in actualites:
        try:
            age = (aujourd_hui - date.fromisoformat(a["date"][:10])).days
        except ValueError:
            continue
        if age > jours or age < 0:
            continue
        sc = a.get("score")
        sc = float(sc) if sc is not None and sc == sc else 0.5 * a.get("ton", 0)
        w = POIDS_IMPACT.get(a.get("impact"), 0.3) * 0.5 ** (age / 10)
        num_ += w * sc
        den += w
        (recents if age <= 7 else anciens).append(sc)
        n_pos += sc >= 0.15
        n_neg += sc <= -0.15
    if den == 0:
        return None
    indice = round(100 * num_ / den)
    if recents and anciens:
        delta = (sum(recents) / len(recents) - sum(anciens) / len(anciens)) * 100
        tendance = "s'améliore" if delta >= 20 else "se dégrade" if delta <= -20 else "stable"
    else:
        tendance = "stable"
    etiquette = ("très négatif" if indice <= -50 else "négatif" if indice <= -15 else
                 "très positif" if indice >= 50 else "positif" if indice >= 15 else "neutre")
    n_total = len(recents) + len(anciens)
    return {"indice": indice, "etiquette": etiquette, "tendance": tendance, "articles": n_total,
            "positifs": n_pos, "negatifs": n_neg, "jours": jours}


def reactions_cours(actualites: list[dict[str, Any]], df: pd.DataFrame | None) -> dict[str, Any] | None:
    """Pour chaque article : variation du cours entre la clôture précédant la publication et 1 / 5 séances
    après. Puis l'impact moyen observé des bonnes et des mauvaises nouvelles sur ce titre."""
    if df is None or df.empty or not actualites:
        return None
    close = df["Close"]
    idx = close.index
    pos_5, neg_5 = [], []
    for a in actualites:
        try:
            jour = pd.Timestamp(a["date"][:10])
        except ValueError:
            continue
        avant = close[idx < jour]
        apres = close[idx >= jour]
        if avant.empty or apres.empty:
            continue
        ref = float(avant.iloc[-1])
        a["reaction_1j"] = round((float(apres.iloc[0]) / ref - 1) * 100, 2)
        if len(apres) >= 5:
            a["reaction_5j"] = round((float(apres.iloc[4]) / ref - 1) * 100, 2)
            if a.get("impact") in ("fort", "moyen"):
                (pos_5 if a["ton"] > 0 else neg_5 if a["ton"] < 0 else []).append(a["reaction_5j"])
    moy = lambda l: round(sum(l) / len(l), 2) if l else None  # noqa: E731
    return {"apres_positives_5j": moy(pos_5), "nb_positives": len(pos_5),
            "apres_negatives_5j": moy(neg_5), "nb_negatives": len(neg_5)}


def _requete_actus(t: Titre) -> tuple[str, dict[str, str], list[str]]:
    """Requête Google Actualités + mots dont l'un doit figurer dans le titre (pertinence)."""
    nom = t.recherche or re.sub(r"\s*\(.*?\)", "", t.nom).strip()
    alias = [nom]
    if t.code:
        alias.append(t.code)
    if t.ticker and re.fullmatch(r"[A-Z]{3,5}", t.ticker.split(".")[0]):
        alias.append(t.ticker.split(".")[0])
    alias += [a.strip() for a in str(t.alias or "").split(",") if a.strip()]
    if t.marche == "MA":
        q, langue = f'"{nom}" when:{JOURS_ACTUALITES}d', {"hl": "fr", "gl": "MA", "ceid": "MA:fr"}
    elif t.marche == "US":
        q, langue = f'"{nom}" (stock OR shares OR earnings) when:{JOURS_ACTUALITES}d', {
            "hl": "en-US", "gl": "US", "ceid": "US:en"}
    else:
        q, langue = f'"{nom}" (action OR bourse OR résultats OR groupe) when:{JOURS_ACTUALITES}d', {
            "hl": "fr", "gl": "FR", "ceid": "FR:fr"}
    return q, langue, alias


def _source_fiable(url: str) -> str | None:
    from urllib.parse import urlparse

    hote = urlparse(url or "").netloc.lower().removeprefix("www.")
    for domaine, nom in SOURCES_FIABLES.items():
        if hote == domaine or hote.endswith("." + domaine):
            return nom
    return None


def collecter_actualites(t: Titre) -> list[dict[str, Any]]:
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime

    q, langue, alias = _requete_actus(t)
    r = requests.get(GNEWS, params={"q": q, **langue}, timeout=20,
                     headers={"User-Agent": CB_HEADERS["User-Agent"]})
    r.raise_for_status()
    racine = ET.fromstring(r.content)
    cles = [_sans_accents(a) for a in alias if len(a) >= 3]
    vus, sortie = set(), []
    for item in racine.iter("item"):
        source_el = item.find("source")
        source = _source_fiable(source_el.get("url", "") if source_el is not None else "")
        if not source:
            continue  # source non reconnue : ignorée
        titre = (item.findtext("title") or "").strip()
        if source_el is not None and source_el.text and titre.endswith(" - " + source_el.text.strip()):
            titre = titre[: -len(source_el.text.strip()) - 3].strip()
        tn = _sans_accents(titre)
        if not any(re.search(r"(?<![a-z0-9])" + re.escape(c) + r"(?![a-z0-9])", tn) for c in cles):
            continue  # l'entreprise n'est pas citée dans le titre : hors sujet
        cle_doublon = re.sub(r"[^a-z0-9]", "", tn)[:80]
        if cle_doublon in vus:
            continue
        vus.add(cle_doublon)
        try:
            publie = parsedate_to_datetime(item.findtext("pubDate") or "").strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            continue
        sortie.append({"date_publication": publie, "id": t.identifiant, "titre": titre, "source": source,
                       "lien": (item.findtext("link") or "").strip(), **classer_actualite(titre)})
    return sortie


def actualites_tous(titres: list[Titre], base: Path | None) -> dict[str, list[dict[str, Any]]]:
    """Collecte en parallèle (au plus toutes les ~4 h), enregistre en base, renvoie 60 jours par titre."""
    from concurrent.futures import ThreadPoolExecutor

    cibles = [t for t in titres if t.type != "etf"]
    nouvelles: list[dict[str, Any]] = []
    echecs = 0
    marqueur = base / "actualites_derniere_collecte.txt" if base is not None else None
    try:
        derniere = datetime.fromisoformat(marqueur.read_text().strip()) if marqueur and marqueur.exists() else None
    except ValueError:
        derniere = None
    if derniere and datetime.now() - derniere < timedelta(hours=3, minutes=45):
        log.info("Actualités collectées à %s : on réutilise la base (prochaine collecte dans ~4 h)",
                 derniere.strftime("%H:%M"))
        cibles = []

    def une(t: Titre) -> list[dict[str, Any]]:
        for essai in range(2):
            try:
                return collecter_actualites(t)
            except Exception as e:  # noqa: BLE001
                log.debug("Actualités %s, essai %d : %s", t.nom, essai + 1, e)
        raise RuntimeError(t.nom)

    with ThreadPoolExecutor(max_workers=6) as pool:
        for t, fut in [(t, pool.submit(une, t)) for t in cibles]:
            try:
                nouvelles += fut.result()
            except Exception:  # noqa: BLE001
                echecs += 1
    if cibles:
        log.info("Actualités : %d articles de sources reconnues (%d titre(s) sans réponse)", len(nouvelles), echecs)
        if marqueur is not None and echecs < len(cibles):
            marqueur.parent.mkdir(parents=True, exist_ok=True)
            marqueur.write_text(datetime.now().isoformat(timespec="minutes"))
    df = pd.DataFrame(nouvelles)
    if base is not None and not df.empty:
        df_base = df.assign(themes=df["themes"].map(lambda x: "|".join(x)),
                            collecte=date.today().isoformat())
        ecrire_table(base, "actualites", df_base, "date_publication")
        df = lire_table(base, "actualites")  # base complète : garde les articles des jours précédents
        df["themes"] = df["themes"].fillna("").map(lambda x: [s for s in str(x).split("|") if s])
    elif base is not None:
        df = lire_table(base, "actualites")
        if not df.empty:
            df["themes"] = df["themes"].fillna("").map(lambda x: [s for s in str(x).split("|") if s])
    if df.empty:
        return {}
    limite = (date.today() - timedelta(days=JOURS_ACTUALITES)).isoformat()
    df = df[df["date_publication"].astype(str) >= limite].sort_values("date_publication", ascending=False)
    par_titre: dict[str, list[dict[str, Any]]] = {}
    for ident, g in df.groupby("id"):
        par_titre[str(ident)] = [
            {"date": str(a["date_publication"])[:10], "titre": a["titre"], "source": a["source"], "lien": a["lien"],
             "themes": a["themes"], "ton": int(a["ton"]), "impact": a["impact"],
             "score": _num(a.get("score")) if _num(a.get("score")) is not None else 0.5 * int(a["ton"])}
            for a in g.to_dict("records")]
    return par_titre


# --------------------------------------------------------------------------------------
# Probabilités historiques : que s'est-il passé quand le titre était dans la même situation ?
# --------------------------------------------------------------------------------------
HORIZONS = {"1 mois": 21, "3 mois": 63, "6 mois": 126}
BANDES_ECART = [(-1e9, 3.0, "0 à 3 %"), (3.0, 8.0, "3 à 8 %"), (8.0, 15.0, "8 à 15 %"),
                (15.0, 30.0, "15 à 30 %"), (30.0, 1e9, "plus de 30 %")]


def _bande(v: float) -> int:
    for i, (lo, hi, _) in enumerate(BANDES_ECART):
        if lo < v <= hi:
            return i
    return len(BANDES_ECART) - 1


def _episodes(positions: np.ndarray, ecart_min: int = 15) -> int:
    """Nombre de périodes distinctes : des jours consécutifs comptent pour un seul épisode."""
    if len(positions) == 0:
        return 0
    return int(1 + np.sum(np.diff(np.sort(positions)) > ecart_min))


def probabilites(df: pd.DataFrame) -> dict[str, Any] | None:
    """Compare la situation du jour aux jours passés semblables du même titre.

    Situation = distance au plus bas sur 1 an (par tranches), niveau du RSI (± 10 points)
    et tendance longue (MM50 au-dessus ou en dessous de la MM200). Si trop peu de cas,
    on assouplit les critères (RSI puis tendance). Pour chaque horizon : probabilité de
    hausse, gain médian, scénario défavorable (10 % des cas les pires), et pour 3 mois la
    probabilité que le cours baisse encore d'au moins 5 % avant la fin de la période.
    """
    close = df["Close"].astype(float)
    if len(close) < 400:
        return None
    bas_1an = df["Low"].rolling(252, min_periods=200).min()
    ecart = (close / bas_1an - 1) * 100
    rsi = rsi_wilder(close)
    tendance = (close.rolling(50).mean() > close.rolling(200).mean()).where(close.rolling(200).count() >= 200)
    e0, r0, t0 = ecart.iloc[-1], rsi.iloc[-1], tendance.iloc[-1]
    if pd.isna(e0) or pd.isna(r0):
        return None
    b0 = _bande(float(e0))
    bandes = ecart.map(lambda v: _bande(v) if pd.notna(v) else -1)
    futurs = {h: close.shift(-n) / close - 1 for h, n in HORIZONS.items()}
    # Plus bas atteint dans les 3 mois suivants (pour « attendre ou acheter maintenant »)
    plus_bas_futur = close[::-1].rolling(63, min_periods=63).min()[::-1].shift(-1) / close - 1

    base = (bandes == b0) & rsi.notna()
    niveaux = [
        ("même distance au plus bas, RSI proche, même tendance",
         base & ((rsi - r0).abs() <= 10) & (tendance == t0)),
        ("même distance au plus bas, même tendance", base & (tendance == t0)),
        ("même distance au plus bas", base),
    ]
    choisi, masque = niveaux[-1]
    for nom, m in niveaux:
        valides = m & futurs["3 mois"].notna()
        if valides.sum() >= 30 and _episodes(np.flatnonzero(valides.to_numpy())) >= 4:
            choisi, masque = nom, m
            break

    resultats: dict[str, Any] = {}
    for h, fut in futurs.items():
        sel = masque & fut.notna()
        tous = fut.dropna()
        if sel.sum() < 10 or len(tous) < 100:
            resultats[h] = None
            continue
        r = fut[sel]
        resultats[h] = {
            "proba_hausse": float((r > 0).mean()),
            "gain_median_pct": float(r.median() * 100),
            "defavorable_pct": float(r.quantile(0.10) * 100),
            "favorable_pct": float(r.quantile(0.90) * 100),
            "jours": int(sel.sum()),
            "episodes": _episodes(np.flatnonzero(sel.to_numpy())),
            "proba_hausse_normale": float((tous > 0).mean()),
            "gain_median_normal_pct": float(tous.median() * 100),
        }
    sel3 = masque & plus_bas_futur.notna()
    if resultats.get("3 mois") and sel3.sum() >= 10:
        resultats["3 mois"]["proba_baisse_5_avant"] = float((plus_bas_futur[sel3] <= -0.05).mean())
        resultats["3 mois"]["baisse_mediane_avant_pct"] = float(plus_bas_futur[sel3].median() * 100)
    if not any(resultats.get(h) for h in HORIZONS):
        return None
    return {
        "situation": (f"à {float(e0):.1f} % de son plus bas 1 an (tranche {BANDES_ECART[b0][2]}), "
                      f"RSI {float(r0):.0f}, tendance longue "
                      f"{'positive' if t0 is True or t0 == 1 else 'négative' if pd.notna(t0) else 'inconnue'}"
                      ).replace(".", ","),
        "criteres": choisi,
        "annees": round(len(close) / 252, 1),
        "horizons": resultats,
    }


def decision(r: "Resultat") -> dict[str, Any]:
    """Synthèse argumentée : arguments pour / contre, verdict et niveau de confiance."""
    pour: list[str] = []
    contre: list[str] = []
    p = (r.proba or {}).get("horizons", {}) if r.proba else {}
    p3 = p.get("3 mois")
    fmt = lambda v: f"{v:+.1f} %".replace(".", ",")  # noqa: E731
    if p3:
        ph, pn = p3["proba_hausse"] * 100, p3["proba_hausse_normale"] * 100
        txt = (f"Dans cette situation, le cours était plus haut 3 mois après dans {ph:.0f} % des cas "
               f"(contre {pn:.0f} % en temps normal), gain médian {fmt(p3['gain_median_pct'])}.")
        (pour if ph >= 60 and ph >= pn else contre if ph < 50 else pour if ph >= pn else contre).append(txt)
        if p3["defavorable_pct"] <= -15:
            contre.append(f"Scénario défavorable (10 % des cas) : {fmt(p3['defavorable_pct'])} en 3 mois.")
        if p3.get("proba_baisse_5_avant") is not None and p3["proba_baisse_5_avant"] >= 0.5:
            contre.append(f"Dans {p3['proba_baisse_5_avant'] * 100:.0f} % des cas, le cours a encore baissé d'au moins "
                          f"5 % dans les 3 mois : acheter en plusieurs fois peut être plus prudent.")
        if p3["episodes"] < 5:
            contre.append(f"Peu de situations comparables dans l'historique ({p3['episodes']} épisodes) : "
                          f"probabilités à prendre avec prudence.")
    p6 = p.get("6 mois")
    if p6 and p6["proba_hausse"] >= 0.65 and p6["gain_median_pct"] > 0:
        pour.append(f"À 6 mois : hausse dans {p6['proba_hausse'] * 100:.0f} % des cas, gain médian "
                    f"{fmt(p6['gain_median_pct'])}.")
    if r.en_alerte:
        pour.append("Cours proche d'un plus bas (" + ", ".join(r.periodes_touchees) + ").")
    i = r.ind
    if i.get("mm50") and i.get("mm200"):
        (pour if i["mm50"] > i["mm200"] else contre).append(
            "Tendance longue positive (MM50 au-dessus de la MM200)." if i["mm50"] > i["mm200"]
            else "Tendance longue négative (MM50 sous la MM200) : la baisse peut continuer.")
    if i.get("rsi") is not None and i["rsi"] < 30:
        pour.append(f"RSI {i['rsi']:.0f} : titre survendu, rebond technique fréquent.")
    if i.get("perf_relative_3m") is not None and -20 <= i["perf_relative_3m"] < -15:  # < -20 : déjà en alarme
        contre.append(f"Baisse bien plus forte que le marché sur 3 mois "
                      f"({i['perf_relative_3m']:+.1f} points d'écart).".replace(".", ",", 1))
    if i.get("volatilite_pct") and i["volatilite_pct"] > 40:
        contre.append(f"Titre très volatil ({i['volatilite_pct']:.0f} % par an).")
    f = r.fond or {}
    if f.get("potentiel_pct") is not None:
        (pour if f["potentiel_pct"] >= 15 else contre if f["potentiel_pct"] < 0 else pour).append(
            f"Objectif des analystes : {fmt(f['potentiel_pct'])} de potentiel"
            + (f" (recommandation « {f['recommandation']} »)." if f.get("recommandation") else "."))
    if f.get("per") is not None and 0 < f["per"] <= 15:
        pour.append(f"Valorisation modérée (PER {f['per']:.1f}).".replace(".", ",", 1))
    for d in r.drapeaux:
        contre.append("Signal d'alarme : " + d + ".")
    limite_30 = (date.today() - timedelta(days=30)).isoformat()
    limite_14 = (date.today() - timedelta(days=14)).isoformat()
    fortes = [a for a in r.actualites if a["impact"] == "fort" and a["date"] >= limite_30]
    neg = [a for a in fortes if a["ton"] < 0]
    posi = [a for a in fortes if a["ton"] > 0]
    jour = lambda a: f"{a['date'][8:10]}/{a['date'][5:7]}"  # noqa: E731
    for a in neg[:3]:
        contre.append(f"Actualité négative ({jour(a)}, {a['source']}, {', '.join(a['themes'])}) : {a['titre']}")
    for a in posi[:3]:
        pour.append(f"Actualité positive ({jour(a)}, {a['source']}, {', '.join(a['themes'])}) : {a['titre']}")
    neg_recente = any(a["date"] >= limite_14 for a in neg)
    se = r.sentiment
    if se and se["articles"] >= 2:
        txt_se = (f"Sentiment de la presse {se['etiquette']} sur {se['jours']} jours (indice {se['indice']:+d}/100, "
                  f"{se['positifs']} article(s) positif(s), {se['negatifs']} négatif(s)), tendance {se['tendance']}.")
        if se["indice"] <= -30:
            contre.append(txt_se)
        elif se["indice"] >= 30:
            pour.append(txt_se)
    im = r.impact_actus or {}
    if im.get("apres_negatives_5j") is not None and im["nb_negatives"] >= 2 and im["apres_negatives_5j"] <= -3:
        contre.append(f"Les mauvaises nouvelles récentes ont pesé : {fmt(im['apres_negatives_5j'])} en moyenne "
                      f"sur 5 séances après publication ({im['nb_negatives']} articles).")
    if im.get("apres_positives_5j") is not None and im["nb_positives"] >= 2 and im["apres_positives_5j"] >= 3:
        pour.append(f"Les bonnes nouvelles récentes ont porté le cours : {fmt(im['apres_positives_5j'])} en moyenne "
                    f"sur 5 séances après publication ({im['nb_positives']} articles).")
    if se and se["indice"] <= -50 and se["articles"] >= 3:
        neg_recente = True  # presse très négative : pas de verdict « Favorable »
    pv = (r.prevision or {}).get("3 mois")
    if pv and pv.get("fiable"):
        txt_ml = (f"Modèle XGBoost (validé sur 1 an de données jamais vues) : {pv['proba_hausse'] * 100:.0f} % de "
                  f"chances de hausse à 3 mois, scénario central {fmt(pv['rendement_median_pct'])}.")
        if pv["proba_hausse"] >= 0.58 and pv["rendement_median_pct"] > 0:
            pour.append(txt_ml)
        elif pv["proba_hausse"] <= 0.42 and pv["rendement_median_pct"] < 0:
            contre.append(txt_ml)
            neg_recente = True  # le modèle fiable voit plutôt une baisse : pas de « Favorable »

    # Verdict
    if not p3:
        verdict, niveau = "Données insuffisantes", "n"
    elif r.drapeaux or p3["proba_hausse"] < 0.5 or p3["gain_median_pct"] < 0:
        verdict, niveau = "Défavorable", "r"
    elif (p3["proba_hausse"] >= 0.6 and p3["proba_hausse"] >= p3["proba_hausse_normale"]
          and p3["gain_median_pct"] > 0 and r.score >= 5):
        verdict, niveau = ("Neutre", "y") if neg_recente else ("Favorable", "g")
        if neg_recente:
            contre.append("Verdict ramené à « Neutre » : actualité négative importante il y a moins de 2 semaines.")
    else:
        verdict, niveau = "Neutre", "y"
    eps = p3["episodes"] if p3 else 0
    confiance = "élevée" if eps >= 8 else "moyenne" if eps >= 5 else "faible"
    return {"verdict": verdict, "niveau": niveau, "confiance": confiance, "pour": pour, "contre": contre}


# --------------------------------------------------------------------------------------
# Carnet d'ordres Maroc : meilleur prix acheteur / vendeur relevés pendant la séance
# --------------------------------------------------------------------------------------
TV_CARNET = ["close", "bid", "ask", "volume", "change"]


def releve_carnet(codes: list[str]) -> pd.DataFrame:
    corps = {"symbols": {"tickers": [f"CSEMA:{c.upper()}" for c in codes], "query": {"types": []}},
             "columns": TV_CARNET}
    r = requests.post(TV_SCAN, json=corps, timeout=30, headers={
        "User-Agent": CB_HEADERS["User-Agent"], "Origin": "https://www.tradingview.com",
        "Referer": "https://www.tradingview.com/"})
    r.raise_for_status()
    from datetime import timezone

    maintenant = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    lignes = []
    for ligne in r.json().get("data") or []:
        v = dict(zip(TV_CARNET, ligne.get("d") or []))
        achat, vente = v.get("bid"), v.get("ask")
        ecart = ((vente - achat) / ((vente + achat) / 2) * 100
                 if isinstance(achat, (int, float)) and isinstance(vente, (int, float)) and achat > 0 and vente > 0
                 else None)
        lignes.append({"horodatage_utc": maintenant, "id": str(ligne.get("s", "")).split(":")[-1].upper(),
                       "dernier": v.get("close"), "meilleur_achat": achat, "meilleure_vente": vente,
                       "ecart_pct": round(ecart, 3) if ecart is not None else None,
                       "volume_cumule": v.get("volume"), "variation_pct": v.get("change")})
    return pd.DataFrame(lignes)


def estimation_carnet_jour(df: pd.DataFrame, ident: str) -> pd.DataFrame:
    """Historique journalier estimé du carnet à partir des cours (pour les jours sans relevé réel).

    - prix moyen du jour ≈ prix typique (plus haut + plus bas + clôture) / 3 ;
    - écart acheteur/vendeur estimé par la méthode de Corwin & Schultz (2012), qui le déduit des plus
      hauts et plus bas de deux séances consécutives, lissé sur 21 séances ;
    - meilleur acheteur / vendeur moyens ≈ prix moyen ∓ la moitié de l'écart ;
    - quantité totale = volume réel de la séance (titres échangés).
    """
    h, lo, c, v = (df[k].astype(float) for k in ("High", "Low", "Close", "Volume"))
    typique = (h + lo + c) / 3
    hl = np.log(h / lo) ** 2
    beta = hl + hl.shift(1)
    gamma = np.log(np.maximum(h, h.shift(1)) / np.minimum(lo, lo.shift(1))) ** 2
    k = 3 - 2 * np.sqrt(2)
    alpha = (np.sqrt(2 * beta) - np.sqrt(beta)) / k - np.sqrt(gamma / k)
    ecart = (2 * (np.exp(alpha) - 1) / (1 + np.exp(alpha))).clip(lower=0)
    ecart_lisse = ecart.rolling(21, min_periods=5).mean()
    return pd.DataFrame({
        "date": df.index.strftime("%Y-%m-%d"), "id": ident, "source": "estimation",
        "prix_moyen": typique.round(4), "achat_moyen": (typique * (1 - ecart_lisse / 2)).round(4),
        "vente_moyenne": (typique * (1 + ecart_lisse / 2)).round(4), "ecart_moyen_pct": (ecart_lisse * 100).round(3),
        "quantite_totale": v, "valeur_echangee_estimee": (v * typique).round(0), "releves": 0,
    })


def agregats_releves(base: Path) -> pd.DataFrame:
    """Moyennes réelles par jour et par valeur à partir des relevés du carnet."""
    df = lire_table(base, "carnet")
    if df.empty:
        return pd.DataFrame()
    df["date"] = df["horodatage_utc"].astype(str).str[:10]
    for col in ("dernier", "meilleur_achat", "meilleure_vente", "ecart_pct", "volume_cumule"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    g = df.sort_values("horodatage_utc").groupby(["date", "id"])
    return pd.DataFrame({
        "prix_moyen": g["dernier"].mean(), "achat_moyen": g["meilleur_achat"].mean(),
        "vente_moyenne": g["meilleure_vente"].mean(), "ecart_moyen_pct": g["ecart_pct"].mean(),
        "quantite_releves": g["volume_cumule"].last(), "releves": g.size(),
    }).reset_index()


def construire_carnet_jour(base: Path, resultats: list["Resultat"]) -> int:
    """Table data/carnet_jour : une ligne par jour et par action marocaine.
    Les jours avec relevés réels remplacent l'estimation (source = « relevés »)."""
    connus = set(lire_table(base, "carnet_jour").get("id", pd.Series(dtype=str)).unique())
    blocs = []
    for r in resultats:
        if r.titre.marche != "MA" or r.df_complet is None:
            continue
        df = r.df_complet if r.titre.identifiant not in connus else r.df_complet.iloc[-80:]
        est = estimation_carnet_jour(df, r.titre.identifiant)
        blocs.append(est if r.titre.identifiant not in connus else est.iloc[-60:])
    if not blocs:
        return 0
    jour = pd.concat(blocs, ignore_index=True)
    reel = agregats_releves(base)
    if not reel.empty:
        jour = jour.merge(reel, on=["date", "id"], how="left", suffixes=("", "_r"))
        a_releve = jour["releves_r"].fillna(0) > 0
        for col in ("prix_moyen", "achat_moyen", "vente_moyenne", "ecart_moyen_pct"):
            m = a_releve & jour[col + "_r"].notna()  # même masque des deux côtés (sinon tailles différentes)
            jour.loc[m, col] = jour.loc[m, col + "_r"]
        jour.loc[a_releve, "releves"] = jour.loc[a_releve, "releves_r"]
        jour.loc[a_releve, "source"] = "relevés"
        manque_qte = jour["quantite_totale"].isna() & jour["quantite_releves"].notna()
        jour.loc[manque_qte, "quantite_totale"] = jour.loc[manque_qte, "quantite_releves"]
        jour = jour.drop(columns=[c for c in jour.columns if c.endswith("_r") or c == "quantite_releves"])
    jour["releves"] = jour["releves"].astype(int)
    return ecrire_table(base, "carnet_jour", jour, "date")


def synthese_carnet(base: Path, code: str) -> dict[str, Any] | None:
    """Pour l'appli : 20 dernières séances (moyennes par jour) et dernier relevé réel."""
    jours = lire_table(base, "carnet_jour")
    if jours.empty:
        return None
    jours = jours[jours["id"] == code.upper()].sort_values("date")
    if jours.empty:
        return None
    recents = jours.tail(20)
    liste = [{"jour": str(j["date"]), "source": str(j["source"]), "releves": int(j["releves"]),
              "prix_moyen": _num(j["prix_moyen"]), "achat_moyen": _num(j["achat_moyen"]),
              "vente_moyenne": _num(j["vente_moyenne"]), "ecart_moyen_pct": _num(j["ecart_moyen_pct"]),
              "quantite": _num(j["quantite_totale"]), "valeur": _num(j.get("valeur_echangee_estimee"))}
             for j in jours.tail(260).to_dict("records")]
    qte = pd.to_numeric(recents["quantite_totale"], errors="coerce")
    sortie: dict[str, Any] = {
        "jours": liste,
        "quantite_moyenne_20j": _num(qte.mean()), "quantite_totale_20j": _num(qte.sum()),
        "ecart_moyen_20j": _num(pd.to_numeric(recents["ecart_moyen_pct"], errors="coerce").mean()),
        "jours_releves": int((recents["source"] == "relevés").sum()), "dernier_releve": None,
    }
    brut = lire_table(base, "carnet")
    if not brut.empty:
        brut = brut[brut["id"] == code.upper()].sort_values("horodatage_utc")
        if not brut.empty:
            d = brut.iloc[-1]
            sortie["dernier_releve"] = {
                "horodatage_utc": str(d["horodatage_utc"]), "meilleur_achat": _num(d["meilleur_achat"]),
                "meilleure_vente": _num(d["meilleure_vente"]), "ecart_pct": _num(d["ecart_pct"])}
    return sortie


def _num(v: Any) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _moy(s: pd.Series) -> float | None:
    s = pd.to_numeric(s, errors="coerce").dropna()
    return float(s.mean()) if len(s) else None


def _dernier(s: pd.Series) -> float | None:
    s = pd.to_numeric(s, errors="coerce").dropna()
    return float(s.iloc[-1]) if len(s) else None


# --------------------------------------------------------------------------------------
# Base de données : fichiers CSV mensuels (petits, versionnés dans GitHub), lus par DuckDB
#   data/cours/AAAA-MM.csv     cours journaliers de chaque titre
#   data/analyses/AAAA-MM.csv  indicateurs, score, probabilités et verdict, chaque soir
#   data/carnet/AAAA-MM.csv    relevés du carnet d'ordres (Maroc) pendant la séance
# --------------------------------------------------------------------------------------
CLES_TABLES = {"cours": ["date", "id"], "analyses": ["date", "id"], "carnet": ["horodatage_utc", "id"],
               "carnet_jour": ["date", "id"], "actualites": ["id", "lien"], "previsions": ["date", "id", "horizon"]}


def lire_table(base: Path, table: str) -> pd.DataFrame:
    fichiers = sorted((base / table).glob("*.csv"))
    if not fichiers:
        return pd.DataFrame()
    return pd.concat([pd.read_csv(f) for f in fichiers], ignore_index=True)


def ecrire_table(base: Path, table: str, df: pd.DataFrame, colonne_date: str) -> int:
    """Ajoute / met à jour des lignes, un fichier par mois. Renvoie le nombre de fichiers modifiés."""
    if df.empty:
        return 0
    dossier = base / table
    dossier.mkdir(parents=True, exist_ok=True)
    cles = CLES_TABLES[table]
    df = df.copy()
    df["_mois"] = df[colonne_date].astype(str).str[:7]
    modifies = 0
    for mois, bloc in df.groupby("_mois"):
        chemin = dossier / f"{mois}.csv"
        nouveau = bloc.drop(columns="_mois")
        if chemin.exists():
            ancien = pd.read_csv(chemin)
            nouveau = pd.concat([ancien, nouveau], ignore_index=True)
        nouveau = (nouveau.drop_duplicates(subset=cles, keep="last")
                   .sort_values(cles).reset_index(drop=True))
        texte = nouveau.to_csv(index=False, float_format="%.6g")
        if not chemin.exists() or chemin.read_text(encoding="utf-8") != texte:
            chemin.write_text(texte, encoding="utf-8")
            modifies += 1
    return modifies


_COURS_BASE: dict[str, pd.DataFrame] = {}


def historique_depuis_base(base: Path, t: Titre) -> pd.DataFrame | None:
    """Repli : si toutes les sources tombent, on reprend l'historique déjà sauvegardé."""
    if str(base) not in _COURS_BASE:
        _COURS_BASE[str(base)] = lire_table(base, "cours")
    df = _COURS_BASE[str(base)]
    if df.empty:
        return None
    df = df[df["id"] == t.identifiant]
    if len(df) < 30:
        return None
    out = pd.DataFrame({"Close": df["cloture"].to_numpy(), "Low": df["bas"].to_numpy(),
                        "High": df["haut"].to_numpy(), "Volume": df["volume"].to_numpy()},
                       index=pd.to_datetime(df["date"]))
    return normaliser(out)


def sauver_base(base: Path, resultats: list["Resultat"]) -> None:
    connus = set(lire_table(base, "cours").get("id", pd.Series(dtype=str)).unique())
    lignes_cours = []
    for r in resultats:
        if r.df_complet is None:
            continue
        df = r.df_complet
        if r.titre.identifiant in connus:  # déjà en base : on ne réécrit que les 60 dernières séances
            df = df.iloc[-60:]
        lignes_cours.append(pd.DataFrame({
            "date": df.index.strftime("%Y-%m-%d"), "id": r.titre.identifiant, "cloture": df["Close"].round(4),
            "bas": df["Low"].round(4), "haut": df["High"].round(4), "volume": df["Volume"]}))
    n1 = ecrire_table(base, "cours", pd.concat(lignes_cours, ignore_index=True), "date") if lignes_cours else 0

    aujourd_hui = date.today().isoformat()
    lignes = []
    for r in resultats:
        p = (r.proba or {}).get("horizons", {}) if r.proba else {}
        ligne = {"date": aujourd_hui, "id": r.titre.identifiant, "nom": r.titre.nom, "marche": r.titre.marche,
                 "secteur": r.titre.secteur, "type": r.titre.type, "devise": r.titre.devise,
                 "date_cours": r.date_cours.isoformat(), "cours": round(r.cours, 4)}
        for per, v in r.periodes.items():
            cle = per.replace(" ", "")
            ligne[f"plus_bas_{cle}"] = round(v["min"], 4)
            ligne[f"ecart_{cle}_pct"] = round(v["ecart_pct"], 3)
        for k in ("rsi", "mm50", "mm200", "pct_b", "volatilite_pct", "volume_relatif", "perf_3m_pct",
                  "perf_relative_3m", "baisse_depuis_haut_pct"):
            ligne[k] = r.ind.get(k)
        vars_ = {v["periode"]: v for v in r.ind.get("variations", [])}
        for per, cle in (("1 jour", "1j"), ("1 semaine", "1s"), ("1 mois", "1m"), ("Depuis le 1er janvier", "ytd"),
                         ("1 an", "1a")):
            ligne[f"var_{cle}_pct"] = round(vars_[per]["pct"], 3) if per in vars_ else None
            ligne[f"var_{cle}_abs"] = round(vars_[per]["abs"], 4) if per in vars_ else None
        for k in ("per", "rendement_pct", "dette_fp", "croissance_bpa_pct", "potentiel_pct"):
            ligne[k] = (r.fond or {}).get(k)
        for h in HORIZONS:
            v = p.get(h) or {}
            cle = h.replace(" ", "")
            ligne[f"proba_hausse_{cle}"] = v.get("proba_hausse")
            ligne[f"gain_median_{cle}_pct"] = v.get("gain_median_pct")
        ligne["sentiment_presse"] = (r.sentiment or {}).get("indice")
        ligne["articles_30j"] = (r.sentiment or {}).get("articles")
        ligne.update({"score": r.score, "verdict": r.verdict, "alerte": r.en_alerte,
                      "prioritaire": r.en_alerte and r.prioritaire,
                      "decision": (r.decision or {}).get("verdict"), "confiance": (r.decision or {}).get("confiance")})
        lignes.append(ligne)
    n2 = ecrire_table(base, "analyses", pd.DataFrame(lignes), "date")
    n3 = construire_carnet_jour(base, resultats)
    log.info("Carnet par jour (Maroc) : %d fichier(s) mis à jour", n3)
    prev = []
    for r in resultats:
        for h, p in (r.prevision or {}).items():
            prev.append({"date": r.date_cours.isoformat()[:10], "id": r.titre.identifiant, "nom": r.titre.nom,
                         "horizon": h, "cours": r.cours, "date_cible": p["date_cible"],
                         "proba_hausse": p["proba_hausse"], "prix_median": p["prix_median"],
                         "prix_bas_80": p["prix_bas_80"], "prix_haut_80": p["prix_haut_80"], "fiable": p["fiable"]})
    if prev:
        ecrire_table(base, "previsions", pd.DataFrame(prev), "date")
    log.info("Base de données : %d fichier(s) cours, %d fichier(s) analyses mis à jour", n1, n2)


def creer_duckdb(base: Path, chemin: Path) -> None:
    """Construit un fichier DuckDB (tables cours, analyses, carnet) à partir des CSV de la base."""
    import duckdb

    con = duckdb.connect(str(chemin))
    for table in CLES_TABLES:
        motif = (base / table / "*.csv").as_posix()
        if list((base / table).glob("*.csv")):
            con.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM read_csv_auto('{motif}', union_by_name=true)")
    con.close()
    log.info("Base DuckDB écrite : %s", chemin)


# --------------------------------------------------------------------------------------
# Interprétation « en clair » : pour quelqu'un qui ne connaît rien à la bourse
# --------------------------------------------------------------------------------------
def _fr(v: float, dec: int = 1) -> str:
    return f"{v:,.{dec}f}".replace(",", " ").replace(".", ",")


def _sur10(p: float) -> str:
    n = int(round(p * 10))
    return f"{n} fois sur 10"


def _raison_simple(r: "Resultat", neg_recente: list[dict[str, Any]]) -> str:
    """Explique en mots simples le principal signal d'alarme."""
    traductions = [
        ("sous-performe fortement", "il baisse beaucoup plus que l'ensemble de la bourse, signe d'un problème "
                                    "propre à l'entreprise"),
        ("entreprise en perte", "l'entreprise perd actuellement de l'argent"),
        ("bénéfices en forte baisse", "ses bénéfices sont en forte baisse"),
        ("bénéfices attendus négatifs", "les analystes s'attendent à ce qu'elle perde de l'argent"),
        ("endettement élevé", "elle est très endettée"),
    ]
    for d in r.drapeaux:
        for cle, simple in traductions:
            if cle in d:
                return simple
    if neg_recente:
        a = neg_recente[0]
        return f"mauvaise nouvelle importante récente ({a['source']} : « {a['titre']} »)"
    return "plusieurs signaux négatifs"


def interpreter(r: "Resultat") -> dict[str, Any]:
    """Traduit tous les indicateurs en phrases simples + avis achat / vente + niveaux à surveiller."""
    d, cours, i, f = r.titre.devise, r.cours, r.ind, r.fond or {}
    px = lambda v: fmt_prix(v, d)  # noqa: E731
    p1 = r.periodes["1 an"]
    bas, haut = p1["min"], p1["max"]
    position = (cours - bas) / (haut - bas) if haut > bas else 0.5
    pr = (r.proba or {}).get("horizons", {}) if r.proba else {}
    p3 = pr.get("3 mois")
    mm50, mm200, rsi = i.get("mm50"), i.get("mm200"), i.get("rsi")
    tendance_hausse = bool(mm200 and cours > mm200 and (not mm50 or mm50 > mm200))
    tendance_baisse = bool(mm200 and cours < mm200 and (not mm50 or mm50 < mm200))
    limite_14 = (date.today() - timedelta(days=14)).isoformat()
    neg_recente = [a for a in r.actualites if a["impact"] == "fort" and a["ton"] < 0 and a["date"] >= limite_14]
    pos_recente = [a for a in r.actualites if a["impact"] == "fort" and a["ton"] > 0 and a["date"] >= limite_14]
    points: list[dict[str, str]] = []

    # 1. Où est le prix ?
    if position <= 0.15:
        txt = (f"Le prix ({px(cours)}) est tout près de son niveau le plus bas de l'année ({px(bas)}). "
               "Il a donc beaucoup baissé : c'est « en solde », mais il faut comprendre pourquoi.")
        icone = "🔻"
    elif position >= 0.85:
        txt = (f"Le prix ({px(cours)}) est proche de son niveau le plus haut de l'année ({px(haut)}). "
               "Il a beaucoup monté : acheter maintenant, c'est payer cher par rapport à l'année écoulée.")
        icone = "🔺"
    else:
        txt = (f"Le prix ({px(cours)}) est au milieu de sa fourchette de l'année "
               f"(entre {px(bas)} et {px(haut)}).")
        icone = "↔️"
    points.append({"icone": icone, "titre": "Le prix aujourd'hui", "texte": txt})

    # 2. Tendance de fond
    if tendance_hausse:
        txt = ("Sur plusieurs mois, le titre est dans une tendance de hausse : son prix est au-dessus de sa moyenne "
               "des 200 dernières séances. Une baisse dans ce contexte est souvent passagère.")
        icone = "📈"
    elif tendance_baisse:
        txt = ("Sur plusieurs mois, le titre est dans une tendance de baisse : son prix est sous sa moyenne des "
               "200 dernières séances. Acheter maintenant, c'est parier sur un retournement qui n'a pas encore eu lieu.")
        icone = "📉"
    else:
        txt = "La tendance de fond n'est pas nette : le titre hésite entre hausse et baisse."
        icone = "➡️"
    points.append({"icone": icone, "titre": "La tendance de fond", "texte": txt})

    # 3. Élan récent (RSI)
    if rsi is not None:
        if rsi < 30:
            txt = (f"Le titre a chuté très vite ces dernières semaines (indicateur RSI à {rsi:.0f} sur 100). "
                   "Les vendeurs finissent souvent par s'essouffler : un rebond est fréquent, sans être garanti.")
        elif rsi > 70:
            txt = (f"Le titre a monté très vite ces dernières semaines (RSI à {rsi:.0f} sur 100). "
                   "Après une telle accélération, une pause ou un petit recul est fréquent.")
        else:
            txt = f"Le rythme récent est normal (RSI à {rsi:.0f} sur 100) : ni emballement, ni panique."
        points.append({"icone": "⚡", "titre": "L'élan récent", "texte": txt})

    # 4. Ce que dit le passé
    fourchette = None
    if p3:
        bas3, haut3 = cours * (1 + p3["defavorable_pct"] / 100), cours * (1 + p3["favorable_pct"] / 100)
        fourchette = {"bas": bas3, "haut": haut3}
        ecart_hab = p3["proba_hausse"] - p3["proba_hausse_normale"]
        compare = ("nettement mieux que d'habitude" if ecart_hab >= 0.08 else
                   "moins bien que d'habitude" if ecart_hab <= -0.08 else "à peu près comme d'habitude")
        txt = (f"Dans le passé, quand ce titre était dans la même situation qu'aujourd'hui, son prix était plus haut "
               f"3 mois après {_sur10(p3['proba_hausse'])}, {compare} ({_sur10(p3['proba_hausse_normale'])} en temps "
               f"normal). Dans 8 cas sur 10, il se trouvait alors entre {px(bas3)} et {px(haut3)}.")
        if p3["episodes"] < 5:
            txt += " Attention : peu de situations comparables, ce chiffre est fragile."
        points.append({"icone": "🕰️", "titre": "Ce que dit le passé", "texte": txt})

    # 5. Le risque (amplitude normale)
    if i.get("volatilite_pct"):
        v3 = i["volatilite_pct"] / 2
        niveau = "faible" if i["volatilite_pct"] < 20 else "élevé" if i["volatilite_pct"] > 35 else "modéré"
        points.append({"icone": "🎢", "titre": "Le risque", "texte":
                       f"Risque {niveau} : sur 3 mois, une variation d'environ ± {_fr(v3, 0)} % est normale pour ce "
                       "titre, à la hausse comme à la baisse. "
                       "N'investis que de l'argent que tu peux laisser plusieurs mois sans en avoir besoin."})

    # 6. Actualités et sentiment de la presse
    se = r.sentiment
    if se and se["articles"] >= 1:
        humeur = {"très négatif": "de façon très négative 😟", "négatif": "plutôt négativement",
                  "neutre": "de façon neutre", "positif": "plutôt positivement",
                  "très positif": "de façon très positive 😀"}[se["etiquette"]]
        evolution = {"s'améliore": "et le ton s'améliore", "se dégrade": "et le ton se dégrade",
                     "stable": "sur un ton stable"}[se["tendance"]]
        txt = (f"Ces {se['jours']} derniers jours, la presse économique parle de ce titre {humeur} "
               f"({se['articles']} article(s) : {se['positifs']} positif(s), {se['negatifs']} négatif(s)), {evolution}.")
        im = r.impact_actus or {}
        if im.get("apres_negatives_5j") is not None and im["nb_negatives"] >= 1:
            txt += f" Après les mauvaises nouvelles, le cours a fait en moyenne {fmt_pct(im['apres_negatives_5j'])} en 5 séances."
        if im.get("apres_positives_5j") is not None and im["nb_positives"] >= 1:
            txt += f" Après les bonnes nouvelles : {fmt_pct(im['apres_positives_5j'])}."
        if neg_recente:
            txt += f" Dernière mauvaise nouvelle importante : « {neg_recente[0]['titre']} » ({neg_recente[0]['source']})."
        elif pos_recente:
            txt += f" Dernière bonne nouvelle importante : « {pos_recente[0]['titre']} » ({pos_recente[0]['source']})."
        points.append({"icone": "📰", "titre": "L'actualité et la presse", "texte": txt})
    elif neg_recente or pos_recente:
        morceaux = []
        if neg_recente:
            morceaux.append(f"une mauvaise nouvelle importante récente ({neg_recente[0]['source']} : "
                            f"« {neg_recente[0]['titre']} »)")
        if pos_recente:
            morceaux.append(f"une bonne nouvelle récente ({pos_recente[0]['source']} : « {pos_recente[0]['titre']} »)")
        points.append({"icone": "📰", "titre": "L'actualité", "texte": "Il y a " + " et ".join(morceaux) +
                       ". Les nouvelles importantes expliquent souvent les fortes variations : lis l'article."})
    elif r.titre.type != "etf":
        points.append({"icone": "📰", "titre": "L'actualité",
                       "texte": "Pas de nouvelle importante ces 2 dernières semaines dans la presse économique reconnue."})

    # 6 bis. Prévision du modèle XGBoost
    pv = (r.prevision or {}).get("3 mois")
    if pv:
        fac = ", ".join(f"{f['libelle']} (pousse à la {f['effet']})" for f in pv.get("facteurs", [])[:3])
        txt = (f"Le modèle d'intelligence artificielle donne {pv['proba_hausse'] * 100:.0f} % de chances que le cours "
               f"soit plus haut dans 3 mois. Scénario central : {fmt_pct(pv['rendement_median_pct'])} ; "
               f"dans 8 cas sur 10, le cours devrait finir entre {fmt_prix(pv['prix_bas_80'], r.titre.devise)} et "
               f"{fmt_prix(pv['prix_haut_80'], r.titre.devise)}. ")
        if fac:
            txt += f"Ce qui pèse le plus dans son calcul : {fac}. "
        if pv.get("fiable"):
            txt += "Sur l'année de test, ce modèle a fait mieux que le hasard pour ce marché : son avis compte dans la décision."
        else:
            txt += ("Attention : sur l'année de test, il n'a pas fait nettement mieux que le hasard pour ce marché, "
                    "donc son avis est montré à titre indicatif et n'entre PAS dans la décision.")
        points.append({"icone": "🤖", "titre": "La prévision de l'intelligence artificielle", "texte": txt})

    # 7. Valorisation / analystes
    phrases = []
    if f.get("per") is not None and f["per"] > 0:
        per = f["per"]
        avis_per = "c'est bon marché" if per < 12 else "c'est un prix raisonnable" if per <= 20 else "c'est cher"
        phrases.append(f"À ce prix, tu paies l'équivalent d'environ {per:.0f} années de bénéfices de l'entreprise : "
                       f"{avis_per} (à comparer aux entreprises du même secteur).")
    elif f.get("marge_nette_pct") is not None and f["marge_nette_pct"] < 0:
        phrases.append("Attention : l'entreprise perd actuellement de l'argent.")
    if f.get("potentiel_pct") is not None:
        phrases.append(f"Les analystes visent {px(f['objectif'])}, soit {fmt_pct(f['potentiel_pct'])} par rapport "
                       "à aujourd'hui" + (f" (avis : {f['recommandation']})." if f.get("recommandation") else "."))
    if phrases:
        points.append({"icone": "🏷️", "titre": "Le prix de l'entreprise", "texte": " ".join(phrases)})

    # 8. Facilité d'achat / vente (Maroc)
    c = r.carnet or {}
    if c.get("ecart_moyen_20j") is not None and c.get("quantite_moyenne_20j"):
        e = c["ecart_moyen_20j"]
        facile = "facile" if e < 0.5 else "moyennement facile" if e < 1.5 else "difficile"
        points.append({"icone": "🔁", "titre": "Facilité d'achat et de vente", "texte":
                       f"Il s'échange environ {_fr(c['quantite_moyenne_20j'], 0)} titres par jour et l'écart entre "
                       f"acheteurs et vendeurs est d'environ {_fr(e, 2)} % : il est {facile} d'acheter ou vendre "
                       "sans perdre sur le prix. Utilise plutôt un ordre « à cours limité »."})

    # ---- Avis achat (tu n'as pas le titre) ----
    dec = (r.decision or {}).get("verdict", "Données insuffisantes")
    attendre_baisse = bool(p3 and p3.get("proba_baisse_5_avant") is not None and p3["proba_baisse_5_avant"] >= 0.5)
    if dec == "Défavorable" and (r.drapeaux or neg_recente):
        achat = ("Éviter pour l'instant", "r",
                 f"Signal d'alerte : {_raison_simple(r, neg_recente)}. Un prix bas peut encore baisser quand "
                 "l'entreprise a un problème : mieux vaut attendre que la situation se clarifie.")
    elif dec == "Défavorable":
        achat = ("Attendre", "r",
                 "Dans le passé, cette situation n'a pas souvent bien fini à court terme. "
                 "Attends un signe de reprise avant d'acheter.")
    elif dec == "Favorable" and (attendre_baisse or tendance_baisse):
        achat = ("Acheter en plusieurs fois", "g",
                 "Les chances sont plutôt bonnes d'après le passé, mais "
                 + ("la tendance de fond est encore à la baisse" if tendance_baisse
                    else "le prix a souvent encore baissé avant de remonter")
                 + ". Achète par exemple en 2 ou 3 fois, à quelques semaines d'écart, et fixe-toi un seuil de sortie "
                 f"sous {px(bas * 0.95)} (5 % sous le plus bas de l'année).")
    elif dec == "Favorable":
        achat = ("Intéressant à l'achat", "g",
                 "La situation a souvent été une bonne occasion par le passé, sans signal d'alarme aujourd'hui.")
    elif r.en_alerte and tendance_baisse:
        achat = ("Attendre un signe de reprise", "y",
                 "Le prix est bas, mais il baisse encore. Un bon signe serait qu'il repasse au-dessus de sa "
                 "moyenne des 50 dernières séances.")
    elif dec == "Données insuffisantes":
        achat = ("Surveiller", "n", "Pas assez d'historique pour juger : à suivre avant de décider.")
    else:
        achat = ("Surveiller", "y", "Rien de décisif pour l'instant : ni vraie occasion, ni danger particulier.")

    # ---- Avis vente (tu as déjà le titre) ----
    proche_haut = position >= 0.9
    if (neg_recente or r.drapeaux) and tendance_baisse:
        vente = ("Protéger ton capital", "r",
                 f"Tendance en baisse et signal d'alerte ({_raison_simple(r, neg_recente)}) : envisage de vendre tout "
                 f"ou partie si le prix passe sous {px(bas)} (son plus bas de l'année).")
    elif rsi is not None and rsi > 70 and proche_haut:
        vente = ("Alléger, prendre une partie des gains", "y",
                 "Le titre a beaucoup et vite monté, près de son plus haut de l'année : vendre une partie permet de "
                 "sécuriser des gains tout en restant investi.")
    elif tendance_baisse and p3 and p3["proba_hausse"] < 0.45:
        vente = ("Surveiller de près", "y",
                 f"La tendance est négative. Fixe-toi un seuil de sortie, par exemple sous {px(bas * 0.95)} "
                 "(5 % sous son plus bas de l'année).")
    elif tendance_hausse or (p3 and p3["proba_hausse"] >= 0.55):
        raison = ("La tendance de fond reste positive" if tendance_hausse else
                  f"Dans le passé, le prix était plus haut 3 mois après {_sur10(p3['proba_hausse'])}" if p3 else
                  "Les signaux restent plutôt favorables")
        vente = ("Conserver", "g", f"{raison} : pas de raison de vendre pour l'instant.")
    else:
        vente = ("Conserver et surveiller", "n", "Pas de signal de vente clair pour l'instant.")

    # ---- Niveaux à surveiller ----
    surveiller = []
    if mm50 and cours < mm50:
        surveiller.append(f"Au-dessus de {px(mm50)} (moyenne des 50 dernières séances) : la reprise se confirme.")
    elif mm50:
        surveiller.append(f"Sous {px(mm50)} (moyenne des 50 dernières séances) : l'élan positif s'affaiblit.")
    surveiller.append(f"Sous {px(bas)} (plus bas de l'année) : nouvelle baisse, prudence.")
    if mm200 and cours < mm200:
        surveiller.append(f"Au-dessus de {px(mm200)} (moyenne des 200 séances) : la tendance de fond redevient positive.")
    if c.get("jours"):
        dernier = c["jours"][-1]
        if dernier.get("achat_moyen"):
            surveiller.append(f"Pour acheter avec un ordre à cours limité, un prix réaliste est autour de "
                              f"{px(dernier['achat_moyen'])} (prix acheteur moyen de la dernière séance).")

    # ---- Phrase clé ----
    if achat[1] == "g":
        cle = f"{r.titre.nom} : une situation qui a souvent été une bonne occasion d'achat par le passé."
    elif achat[0] == "Éviter pour l'instant":
        cle = f"{r.titre.nom} : prudence — {_raison_simple(r, neg_recente)}."
    elif r.en_alerte and tendance_baisse:
        cle = f"{r.titre.nom} est au plus bas, mais la baisse n'est pas terminée : mieux vaut attendre un signe de reprise."
    elif r.en_alerte:
        cle = f"{r.titre.nom} est à un prix bas dans une tendance qui reste correcte : à étudier de près."
    elif proche_haut:
        cle = f"{r.titre.nom} est proche de son plus haut de l'année : pas le moment idéal pour acheter."
    else:
        cle = f"{r.titre.nom} : pas de signal fort aujourd'hui, à surveiller."
    return {"phrase": cle, "points": points,
            "achat": {"avis": achat[0], "niveau": achat[1], "texte": achat[2]},
            "vente": {"avis": vente[0], "niveau": vente[1], "texte": vente[2]},
            "surveiller": surveiller, "fourchette_3m": fourchette}


# --------------------------------------------------------------------------------------
# Export pour l'appli mobile
# --------------------------------------------------------------------------------------
def _propre(v: Any) -> Any:
    """Convertit en types JSON (NaN -> None, numpy -> float, dates -> ISO)."""
    if isinstance(v, dict):
        return {k: _propre(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_propre(x) for x in v]
    if isinstance(v, (np.bool_, bool)):
        return bool(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (float, np.floating)):
        return None if not math.isfinite(float(v)) else round(float(v), 4)
    if isinstance(v, (date, pd.Timestamp)):
        return v.isoformat()[:10]
    return v


def resultat_vers_dict(r: Resultat) -> dict[str, Any]:
    h = r.historique if r.historique is not None else pd.Series(dtype=float)
    t0 = h.index[0] if len(h) else None
    return _propre({
        "id": r.titre.identifiant, "nom": r.titre.nom, "type": r.titre.type, "marche": r.titre.marche,
        "code": r.titre.code, "ticker": r.titre.ticker, "isin": r.titre.isin, "pays": r.titre.pays,
        "indices": r.titre.indices, "origine": r.titre.origine, "secteur": r.titre.secteur, "devise": r.titre.devise, "symbole": SYMBOLES.get(r.titre.devise, r.titre.devise),
        "source": r.titre.source, "cours": r.cours, "date": r.date_cours,
        "periodes": r.periodes, "ind": r.ind, "fond": r.fond, "score": r.score, "verdict": r.verdict,
        "criteres": r.criteres, "drapeaux": r.drapeaux, "lectures": r.lectures,
        "alerte": r.en_alerte, "prioritaire": r.en_alerte and r.prioritaire,
        # Historique compact : date de départ + décalages en jours + clôtures
        "h": {"t0": t0, "d": [int((x - t0).days) for x in h.index] if t0 is not None else [],
              "c": [round(float(x), 2 if abs(x) >= 10 else 4) for x in h.to_numpy()]},
        "proba": r.proba, "decision": r.decision, "carnet": r.carnet, "actualites": r.actualites[:15],
        "sentiment": r.sentiment, "impact_actus": r.impact_actus,
        "interpretation": r.interpretation, "prevision": r.prevision,
        "vol": ({k: r.quant.get(k) for k in ("vol_prevue_pct", "vol_long_terme_pct", "demi_vie_jours", "modele",
                                               "persistance", "gamma", "nu")} if r.quant else None),
    })


CLES_LISTE = ("id", "nom", "type", "marche", "code", "ticker", "pays", "indices", "origine", "secteur", "devise",
              "symbole", "cours", "date", "score", "verdict", "alerte", "prioritaire", "vol")


def resume_liste(d: dict[str, Any]) -> dict[str, Any]:
    """Version légère d'un titre pour les listes, l'accueil et le portefeuille (le détail est chargé à part)."""
    out = {k: d.get(k) for k in CLES_LISTE if d.get(k) is not None}
    out["periodes"] = {p: {"ecart_pct": v.get("ecart_pct"), "touche": v.get("touche")}
                       for p, v in (d.get("periodes") or {}).items()}
    ind = d.get("ind") or {}
    out["ind"] = {"variations": [v for v in ind.get("variations") or [] if v.get("periode") == "1 jour"],
                  "baisse_depuis_haut_pct": ind.get("baisse_depuis_haut_pct"), "rsi": ind.get("rsi")}
    h3 = ((d.get("proba") or {}).get("horizons") or {}).get("3 mois")
    if h3:
        out["proba"] = {"horizons": {"3 mois": {"proba_hausse": h3.get("proba_hausse")}}}
    if d.get("decision"):
        out["decision"] = {"verdict": d["decision"].get("verdict")}
    ach = (d.get("interpretation") or {}).get("achat")
    if ach:
        out["interpretation"] = {"achat": {"avis": ach.get("avis"), "niveau": ach.get("niveau")}}
    if d.get("prevision"):
        out["prevision"] = {h: {k: v for k, v in p.items() if k != "facteurs"} for h, p in d["prevision"].items()}
    lim = (date.today() - timedelta(days=14)).isoformat()
    out["actu_neg"] = any(a.get("impact") == "fort" and (a.get("ton") or 0) < 0 and (a.get("date") or "") >= lim
                          for a in d.get("actualites") or [])
    out["nb_actus"] = len(d.get("actualites") or [])
    return out


def _resume_modele(m: dict[str, Any] | None) -> dict[str, Any] | None:
    """Métriques du modèle pour l'appli (sans le détail par titre, déjà dans chaque fiche)."""
    if not m:
        return None
    out = {k: v for k, v in m.items() if k != "horizons"}
    out["horizons"] = {h: {k: v for k, v in x.items() if k != "par_titre"} for h, x in m.get("horizons", {}).items()}
    return _propre(out)


def ecrire_site(dossier: Path, resultats: list[Resultat], erreurs: list[tuple[Titre, str]],
                marge: float, demo: bool) -> None:
    """Copie l'appli (dossier app/) et écrit data.json à côté."""
    import shutil

    ici = Path(__file__).resolve().parent
    source = ici / "app"
    dossier.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, dossier, dirs_exist_ok=True)
    else:  # fichiers de l'appli déposés à la racine du dépôt (envoi depuis un iPhone)
        for nom in ("index.html", "manifest.webmanifest", "sw.js", "icon-180.png", "icon-512.png"):
            if (ici / nom).exists():
                shutil.copy2(ici / nom, dossier / nom)
            else:
                log.warning("Fichier de l'appli manquant : %s", nom)
    # empreinte de l'appli : la page se recharge d'elle-même quand une nouvelle version est publiée
    import hashlib

    page = dossier / "index.html"
    version = ""
    if page.exists():
        contenu = page.read_text(encoding="utf-8")
        version = hashlib.sha1(contenu.encode()).hexdigest()[:12]
        page.write_text(contenu.replace("__VERSION_APPLI__", version), encoding="utf-8")
    data = {
        "version_appli": version,
        "genere_le": datetime.now().strftime("%Y-%m-%dT%H:%M"),
        "demo": demo,
        "marge_pct": marge,
        "periodes": [p for p, _ in PERIODES],
        "titres": [],
        "erreurs": [{"nom": t.nom, "id": t.identifiant, "message": m} for t, m in erreurs],
        "glossaire": [{"titre": a, "texte": b} for a, b in GLOSSAIRE],
        "modele": _resume_modele(ML_METRIQUES),
        "regimes": (QUANT_GLOBAL or {}).get("regimes"),
        "changes": (QUANT_GLOBAL or {}).get("changes"),
    }
    # un fichier détaillé par titre (chargé à l'ouverture de la fiche) + une liste légère dans data.json
    (dossier / "titres").mkdir(parents=True, exist_ok=True)
    actus_fortes = []
    for r in resultats:
        d = resultat_vers_dict(r)
        (dossier / "titres" / f"{r.titre.identifiant}.json").write_text(
            json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        data["titres"].append(resume_liste(d))
        actus_fortes += [{**a, "id": d["id"], "nom": d["nom"]} for a in d.get("actualites") or [] if a.get("impact") == "fort"]
    data["actus_fortes"] = sorted(actus_fortes, key=lambda a: a.get("date") or "", reverse=True)[:30]
    try:
        import quant

        quant.ecrire_quant(dossier, resultats)
    except Exception as e:  # noqa: BLE001
        log.warning("Fichiers quant non écrits : %s", e)
    (dossier / "data.json").write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                                       encoding="utf-8")
    log.info("Appli écrite dans %s (%d titres)", dossier, len(resultats))


# --------------------------------------------------------------------------------------
# Envoi e-mail
# --------------------------------------------------------------------------------------
def envoyer_email(destinataire: str, sujet: str, html: str, texte: str) -> None:
    user = os.environ.get("GMAIL_USER")
    mdp = os.environ.get("GMAIL_APP_PASSWORD")
    if not user or not mdp:
        raise RuntimeError("Variables GMAIL_USER et GMAIL_APP_PASSWORD manquantes.")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = sujet
    msg["From"] = f"Veille Bourse <{user}>"
    msg["To"] = destinataire
    msg.attach(MIMEText(texte, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    import re as _re
    brut_user, brut_mdp = user, mdp
    user = _re.sub(r"[^\x21-\x7e]", "", user).strip("\"'<>")  # caractères invisibles, guillemets
    mdp = _re.sub(r"[^A-Za-z0-9]", "", mdp)  # un mot de passe d'application = 16 lettres
    log.info("Diagnostic Gmail : adresse de %d caractères (%d retirés), contient @ : %s, se termine par %s ; "
             "mot de passe de %d caractères (%d retirés), lettres minuscules uniquement : %s",
             len(user), len(brut_user) - len(user), "@" in user, user.split("@")[-1] if "@" in user else "?",
             len(mdp), len(brut_mdp) - len(mdp), mdp.isalpha() and mdp.islower())
    if len(mdp) != 16:
        log.warning("Le mot de passe d'application Gmail fait %d caractères au lieu de 16 : vérifie le secret "
                    "GMAIL_APP_PASSWORD (il se crée sur myaccount.google.com/apppasswords).", len(mdp))
    msg.replace_header("From", f"Veille Bourse <{user}>")
    derniere: Exception | None = None
    for mode in ("ssl465", "starttls587"):
        etape = "connexion"
        try:
            if mode == "ssl465":
                smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)
            else:
                smtp = smtplib.SMTP("smtp.gmail.com", 587, timeout=60)
                smtp.ehlo()
                smtp.starttls()
            with smtp:
                smtp.ehlo()
                etape = "identification"
                smtp.login(user, mdp)
                etape = "envoi"
                smtp.sendmail(user, [destinataire], msg.as_string())
            log.info("E-mail envoyé à %s (%s)", destinataire, mode)
            return
        except smtplib.SMTPAuthenticationError as e:
            raise RuntimeError("Gmail refuse l'identification : vérifie GMAIL_USER (adresse Gmail complète) et "
                               "GMAIL_APP_PASSWORD (mot de passe d'application de 16 lettres, validation en "
                               f"2 étapes activée). Détail : {e.smtp_code} {e.smtp_error!r}") from e
        except Exception as e:  # noqa: BLE001
            log.warning("E-mail (%s) : échec à l'étape « %s » : %s: %s", mode, etape, type(e).__name__, e)
            derniere = e
    raise RuntimeError(f"envoi impossible ({derniere})")


# --------------------------------------------------------------------------------------
# Données de démonstration (test hors ligne)
# --------------------------------------------------------------------------------------
def donnees_demo(graine: int, tendance_fin: float) -> pd.DataFrame:
    rng = np.random.default_rng(graine)
    jours = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=252 * ANNEES_HISTORIQUE)
    rend = rng.normal(0.0003, 0.015, len(jours))
    rend[-40:] += tendance_fin / 40
    close = 100 * np.exp(np.cumsum(rend))
    bruit = np.abs(rng.normal(0, 0.006, len(jours)))
    vol = rng.integers(50_000, 150_000, len(jours)).astype(float)
    vol[-1] *= 2.5 if tendance_fin < 0 else 1
    return pd.DataFrame({"Close": close, "Low": close * (1 - bruit), "High": close * (1 + bruit),
                         "Volume": vol}, index=jours)


def fond_demo(i: int) -> dict[str, float | None]:
    jeux = [
        {"per": 14.2, "per_prev": 12.8, "rendement_pct": 3.1, "dette_fp": 0.6,
         "croissance_ca_pct": 5.4, "croissance_bpa_pct": 8.1, "marge_nette_pct": 11.0},
        {"per": None, "per_prev": -5.0, "rendement_pct": 0.0, "dette_fp": 3.1,
         "croissance_ca_pct": -8.0, "croissance_bpa_pct": -45.0, "marge_nette_pct": -4.0},
        {"per": 28.0, "per_prev": 24.0, "rendement_pct": 0.5, "dette_fp": 1.4,
         "croissance_ca_pct": 12.0, "croissance_bpa_pct": 15.0, "marge_nette_pct": 22.0},
    ]
    return jeux[i % len(jeux)]


# --------------------------------------------------------------------------------------
# Programme principal
# --------------------------------------------------------------------------------------
def enrichir_fond(r: Resultat) -> None:
    """Ajoute les informations saisies à la main (PER, dividende, objectif d'analystes)."""
    t, f = r.titre, dict(r.fond or {})
    if t.per is not None:
        f["per"] = float(t.per)
    if t.dividende is not None:
        f["rendement_pct"] = float(t.dividende)
    if t.objectif:
        f["objectif"] = float(t.objectif)
        f["potentiel_pct"] = (float(t.objectif) / r.cours - 1) * 100
    if t.recommandation:
        f["recommandation"] = str(t.recommandation)
    r.fond = f


def pays_de(t: Titre) -> str:
    if t.marche == "MA":
        return "Maroc"
    if t.marche == "US":
        return "États-Unis"
    import univers

    suf = next((s for s in univers.SUFFIXES if (t.ticker or "").endswith(s)), None)
    return univers.SUFFIXES[suf][1] if suf else "Europe"


def etendre_univers(config: Config, base: Path | None) -> None:
    """Ajoute les sociétés des grands indices (data/univers.csv, reconstruit chaque mois)."""
    for t in config.titres:
        t.pays = t.pays or pays_de(t)
    if not config.univers or base is None:
        return
    import profils
    import univers

    deja = {t.ticker for t in config.titres if t.ticker}
    try:
        df = univers.construire_univers(base / "univers.csv", deja)
    except Exception as e:  # noqa: BLE001
        log.warning("Univers élargi indisponible : %s", e)
        df = pd.read_csv(base / "univers.csv") if (base / "univers.csv").exists() else None
    if df is None or df.empty:
        return
    membres = dict(zip(df["ticker"], df["indices"]))
    for t in config.titres:
        if t.ticker in membres:
            t.indices = membres[t.ticker]
    n = 0
    for row in df.itertuples(index=False):
        if row.ticker in deja:
            continue
        secteur = row.secteur
        if secteur == "Autre":  # secteur inconnu dans la page d'indice : celui de Yahoo (profil)
            y = (profils.lire_profil(base, row.ticker) or {}).get("yahoo") or {}
            secteur = univers.secteur_fr(y.get("secteur"), y.get("industrie"))
        config.titres.append(Titre(nom=row.nom, ticker=row.ticker, marche=row.marche, devise=row.devise,
                                   secteur=secteur, type="action", pays=row.pays, indices=row.indices,
                                   origine="univers"))
        n += 1
    log.info("Univers élargi : %d sociétés ajoutées (%d titres au total)", n, len(config.titres))


def fondamentaux_profil(base: Path | None, t: Titre, cours: float) -> dict[str, float | None] | None:
    """Fondamentaux tirés du profil Yahoo en cache (rafraîchi chaque mois) ; le PER suit le cours du jour."""
    if base is None or t.type != "action" or not t.ticker:
        return None
    import profils

    y = (profils.lire_profil(base, t.identifiant) or {}).get("yahoo") or {}
    if not y.get("cours_ref"):
        return None
    ratio = cours / y["cours_ref"] if y["cours_ref"] else 1.0
    pc = lambda v: v * 100 if v is not None else None  # noqa: E731
    return {
        "per": y["per"] * ratio if y.get("per") else None,
        "per_prev": y["per_prev"] * ratio if y.get("per_prev") else None,
        "rendement_pct": pc(y["rendement_div"] / ratio) if y.get("rendement_div") is not None else None,
        "dette_fp": y.get("dette_fp"),
        "croissance_ca_pct": pc(y.get("croissance_ca")),
        "croissance_bpa_pct": pc(y.get("croissance_bpa")),
        "marge_nette_pct": pc(y.get("marge_nette")),
    }


ML_METRIQUES: dict[str, Any] | None = None
QUANT_GLOBAL: dict[str, Any] | None = None


def executer(config: Config, demo: bool, base: Path | None = None, avec_ml: bool = True
             ) -> tuple[list[Resultat], list[tuple[Titre, str]]]:
    indices: dict[str, pd.DataFrame | None] = {}
    resultats: list[Resultat] = []
    erreurs: list[tuple[Titre, str]] = []
    groupe: dict[str, pd.DataFrame] = {}
    if not demo:
        try:
            groupe = precharger_yahoo([t.ticker for t in config.titres if t.source == "yahoo" and t.ticker],
                                      cache=config.dossier / "cache" / "historique.parquet")
        except Exception as e:  # noqa: BLE001 — repli titre par titre
            log.warning("Téléchargement groupé impossible (%s), repli titre par titre.", e)
    for i, t in enumerate(config.titres):
        if t.origine == "config" or i % 200 == 0:
            log.info("Analyse de %s (%s)", t.nom, t.identifiant)
        try:
            if demo:
                df = normaliser(donnees_demo(i, tendance_fin=[-0.30, -0.18, 0.10, -0.25][i % 4]))
                indice = normaliser(donnees_demo(1000 + len(t.marche), -0.05))
                fond = fond_demo(i) if t.type == "action" and t.source == "yahoo" else {}
            else:
                df = groupe.get(t.ticker) if t.ticker else None
                if df is None:
                    df = charger_historique(t, config.dossier)
                if t.marche not in indices:
                    indices[t.marche] = charger_indice(config.indices.get(t.marche), config.dossier)
                indice = indices[t.marche]
                fond = fondamentaux_profil(base, t, float(df["Close"].iloc[-1]))
                if fond is None:  # pas encore de profil : appel direct (titres suivis seulement)
                    fond = charger_fondamentaux(t) if t.origine == "config" else {}
            resultats.append(analyser(t, df, indice, fond, config.marge_pct))
        except DonneesIndisponibles as e:
            log.warning("%s : %s", t.nom, e)
            df_base = (historique_depuis_base(base, t) if base is not None and not demo and t.origine == "config"
                       else None)
            if df_base is not None:
                r = analyser(t, df_base, None, {}, config.marge_pct)
                r.lectures.append(f"Source indisponible aujourd'hui : analyse faite avec la base de données "
                                  f"(dernier cours du {r.date_cours:%d/%m/%Y}).")
                resultats.append(r)
            else:
                erreurs.append((t, str(e)))
        except Exception as e:  # noqa: BLE001 — un titre en erreur ne bloque pas les autres
            log.exception("Erreur inattendue sur %s", t.nom)
            erreurs.append((t, f"erreur inattendue : {e}"))

    # Repli TradingView pour les actions marocaines dont l'historique n'a pas pu être téléchargé
    a_rattraper = [(t, m) for t, m in erreurs if t.source == "casablanca" and t.code]
    if a_rattraper and not demo:
        try:
            instantanes = tradingview_instantanes([t.code for t, _ in a_rattraper])  # type: ignore[misc]
        except Exception as e:  # noqa: BLE001
            log.warning("TradingView indisponible : %s", e)
            instantanes = {}
            erreurs = [(t, m + f" | TradingView : {e}") if (t, m) in a_rattraper else (t, m) for t, m in erreurs]
        for t, m in a_rattraper:
            d = instantanes.get(str(t.code).upper())
            if not d:
                if instantanes:
                    erreurs = [(x, y + " | TradingView : aucune donnée pour ce code") if x is t else (x, y)
                               for x, y in erreurs]
                continue
            try:
                resultats.append(analyser_instantane(t, d, config.marge_pct))
                erreurs = [(x, y) for x, y in erreurs if x is not t]
                log.info("%s : données instantanées TradingView", t.nom)
            except Exception as e:  # noqa: BLE001
                log.warning("%s : TradingView inexploitable (%s)", t.nom, e)
        manquants = [t.nom for t, _ in a_rattraper if str(t.code).upper() not in instantanes]
        if instantanes and manquants:
            log.warning("TradingView sans données pour : %s", ", ".join(manquants))

    # Dernier repli Maroc : base de données ; puis enrichissements (probabilités, décision, carnet)
    if base is not None and not demo:
        for t, m in list(erreurs):
            if t.origine != "config":
                continue
            df_base = historique_depuis_base(base, t)
            if df_base is not None:
                r = analyser(t, df_base, None, {}, config.marge_pct)
                r.lectures.append(f"Source indisponible aujourd'hui : analyse faite avec la base de données "
                                  f"(dernier cours du {r.date_cours:%d/%m/%Y}).")
                resultats.append(r)
                erreurs = [(x, y) for x, y in erreurs if x is not t]
    actus: dict[str, list[dict[str, Any]]] = {}
    if not demo:
        try:
            top_univers = sorted((r for r in resultats if r.titre.origine == "univers" and r.en_alerte),
                                 key=lambda r: (not r.prioritaire, -r.score))[:40]
            cibles = [t for t in config.titres if t.origine == "config"] + [r.titre for r in top_univers]
            actus = actualites_tous(cibles, base)
        except Exception as e:  # noqa: BLE001 — les actualités ne doivent jamais bloquer l'analyse
            log.warning("Actualités indisponibles : %s", e)
    for r in resultats:
        r.actualites = actus.get(r.titre.identifiant, [])
        try:
            r.impact_actus = reactions_cours(r.actualites, r.df_complet)
            r.sentiment = sentiment_presse(r.actualites)
        except Exception as e:  # noqa: BLE001
            log.warning("Sentiment impossible pour %s : %s", r.titre.nom, e)
        enrichir_fond(r)
        try:
            r.proba = probabilites(r.df_complet) if r.df_complet is not None else None
        except Exception as e:  # noqa: BLE001
            log.warning("Probabilités impossibles pour %s : %s", r.titre.nom, e)
    global ML_METRIQUES
    if avec_ml:
        try:
            import modele_ml

            ML_METRIQUES = modele_ml.executer_ml(resultats, base, config.dossier / "modeles",
                                                 avec_externe=not demo)
        except Exception as e:  # noqa: BLE001 — le modèle est un plus, jamais bloquant
            log.warning("Prévisions XGBoost indisponibles : %s", e)
    global QUANT_GLOBAL
    try:
        import quant

        QUANT_GLOBAL = quant.executer_quant(resultats, avec_externe=not demo,
                                            cache=config.dossier / "modeles" / "garch.json")
    except Exception as e:  # noqa: BLE001 — jamais bloquant
        log.warning("Calculs quantitatifs (GARCH, régimes) indisponibles : %s", e)
    for r in resultats:
        r.decision = decision(r)
    return resultats, erreurs


def main() -> int:
    ap = argparse.ArgumentParser(description="Veille des plus bas boursiers avec alerte e-mail.")
    ap.add_argument("--config", default=str(Path(__file__).with_name("config.yaml")))
    ap.add_argument("--dry-run", action="store_true", help="n'envoie pas l'e-mail, écrit rapport.html")
    ap.add_argument("--demo", action="store_true", help="données fictives, sans connexion (implique --dry-run)")
    ap.add_argument("--sortie", default="rapport.html", help="fichier HTML écrit en --dry-run")
    ap.add_argument("--site", help="dossier où écrire l'appli (app/ + data.json), ex. _site")
    ap.add_argument("--base", help="dossier de la base de données (par défaut : data/ à côté du programme)")
    ap.add_argument("--carnet", action="store_true",
                    help="relève seulement le carnet d'ordres des actions marocaines (pendant la séance)")
    ap.add_argument("--duckdb", help="construit un fichier DuckDB à partir de la base, ex. veille.duckdb")
    ap.add_argument("--sans-ml", action="store_true", help="désactive les prévisions XGBoost")
    ap.add_argument("--sans-profils", action="store_true", help="ne met pas à jour les profils d'entreprise")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    config = charger_config(Path(args.config))
    base = Path(args.base) if args.base else (None if args.demo else config.dossier / "data")
    if not args.carnet and not args.duckdb:
        etendre_univers(config, base)
    if args.duckdb:
        creer_duckdb(base or config.dossier / "data", Path(args.duckdb))
        return 0
    if args.carnet:
        codes = [t.code for t in config.titres if t.source == "casablanca" and t.code]
        releve = releve_carnet(codes)  # type: ignore[arg-type]
        n = ecrire_table(base or config.dossier / "data", "carnet", releve, "horodatage_utc")
        log.info("Carnet d'ordres : %d valeurs relevées (%d fichier(s) mis à jour)", len(releve), n)
        return 0
    resultats, erreurs = executer(config, args.demo, base, avec_ml=not args.sans_ml)
    if base is not None and resultats:
        try:
            sauver_base(base, [r for r in resultats if r.titre.origine == "config"])  # base Git : titres suivis
        except Exception as e:  # noqa: BLE001 — la sauvegarde ne doit pas bloquer l'appli ni l'e-mail
            log.error("Sauvegarde de la base impossible : %s", e)
        for r in resultats:  # carnet affiché dans l'appli, lu dans la base fraîchement mise à jour
            if r.titre.marche == "MA" and r.titre.code:
                try:
                    r.carnet = synthese_carnet(base, r.titre.code)
                except Exception as e:  # noqa: BLE001
                    log.warning("Carnet illisible pour %s : %s", r.titre.nom, e)
    if not resultats:
        log.error("Aucun titre n'a pu être analysé.")
    for r in resultats:
        try:
            r.interpretation = interpreter(r)
        except Exception as e:  # noqa: BLE001
            log.warning("Interprétation impossible pour %s : %s", r.titre.nom, e)
    # e-mail : ton portefeuille + les meilleures alertes du jour (sinon des centaines de lignes)
    pf = set(config.portefeuille)
    top = sorted((r for r in resultats if r.en_alerte and r.titre.identifiant not in pf),
                 key=lambda r: (not r.prioritaire, -r.score))[:config.email_top]
    pour_email = [r for r in resultats if r.titre.identifiant in pf] + top
    erreurs_email = [(t, m) for t, m in erreurs if t.origine == "config"]
    html = generer_html(pour_email, erreurs_email, config.marge_pct, config.app_url)
    if base is not None and not args.demo and not args.sans_profils:
        try:
            import profils

            profils.mettre_a_jour_profils(config.titres, base)
        except Exception as e:  # noqa: BLE001 — jamais bloquant
            log.warning("Profils d'entreprise non mis à jour : %s", e)
    if args.site:
        ecrire_site(Path(args.site), resultats, erreurs, config.marge_pct, args.demo)
        try:
            import profils

            log.info("Profils copiés dans l'appli : %d", profils.ecrire_profils_site(Path(args.site), base, resultats))
        except Exception as e:  # noqa: BLE001
            log.warning("Profils non copiés : %s", e)
    texte = generer_texte(pour_email, erreurs_email)

    nb_alertes = sum(r.en_alerte for r in resultats)
    nb_prio = sum(r.en_alerte and r.prioritaire for r in resultats)
    if nb_alertes:
        noms = ", ".join(r.titre.nom for r in pour_email if r.en_alerte)[:120]
        sujet = f"📉 {nb_alertes} alerte(s) plus bas{f' dont {nb_prio} prioritaire(s)' if nb_prio else ''} — {noms}"
    else:
        sujet = f"Veille bourse {date.today():%d/%m/%Y} — aucune alerte"

    if args.dry_run or args.demo:
        Path(args.sortie).write_text(html, encoding="utf-8")
        print(texte)
        log.info("Rapport écrit dans %s (sujet : %s)", args.sortie, sujet)
        return 0
    # Plusieurs analyses par jour : e-mail seulement pour les titres NOUVELLEMENT en alerte (pas déjà
    # signalés dans les dernières 24 h) ; le récapitulatif sans alerte, lui, part au plus une fois par jour.
    etat_chemin = (base or config.dossier / "data") / "alertes_envoyees.json"
    try:
        etat = json.loads(etat_chemin.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        etat = {}
    maintenant = datetime.now()
    recent = lambda cle: cle in etat and maintenant - datetime.fromisoformat(etat[cle]) < timedelta(hours=24)  # noqa: E731
    nouvelles = [r for r in pour_email if r.en_alerte and not recent(r.titre.identifiant)]
    if nouvelles:
        noms = ", ".join(r.titre.nom for r in nouvelles)[:120]
        sujet = (f"📉 {len(nouvelles)} nouvelle(s) alerte(s) plus bas — {noms}"
                 + (f" ({nb_alertes} titres en alerte au total)" if nb_alertes > len(nouvelles) else ""))
    envoyer = bool(nouvelles) or (config.envoyer_sans_alerte and not recent("_recap"))
    if envoyer:
        try:
            envoyer_email(config.destinataire, sujet, html, texte)
            for r in nouvelles:
                etat[r.titre.identifiant] = maintenant.isoformat(timespec="minutes")
            etat["_recap"] = maintenant.isoformat(timespec="minutes")
            etat = {k: v for k, v in etat.items() if maintenant - datetime.fromisoformat(v) < timedelta(days=7)}
            etat_chemin.parent.mkdir(parents=True, exist_ok=True)
            etat_chemin.write_text(json.dumps(etat, indent=1, sort_keys=True), encoding="utf-8")
        except Exception as e:  # noqa: BLE001 — l'appli doit être publiée même si l'e-mail échoue
            log.error("Échec de l'envoi de l'e-mail : %s", e)
    else:
        log.info("Pas de nouvelle alerte depuis le dernier e-mail : aucun e-mail envoyé.")
    return 0 if resultats else 1


if __name__ == "__main__":
    sys.exit(main())
