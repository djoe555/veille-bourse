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

ANNEES_HISTORIQUE = 3  # 2 ans + marge pour la MM200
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


def normaliser(df: pd.DataFrame) -> pd.DataFrame:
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
    if len(df) < 30:
        raise DonneesIndisponibles(f"Historique trop court ({len(df)} séances).")
    return df


def charger_yahoo(ticker: str) -> pd.DataFrame:
    import yfinance as yf

    df = yf.Ticker(ticker).history(period=f"{ANNEES_HISTORIQUE}y", auto_adjust=False, actions=False)
    if df is None or df.empty:
        raise DonneesIndisponibles(f"Yahoo Finance ne renvoie rien pour {ticker}.")
    return normaliser(df)


def precharger_yahoo(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """Télécharge l'historique de tous les tickers Yahoo en un seul appel groupé."""
    if not tickers:
        return {}
    import yfinance as yf

    log.info("Téléchargement groupé Yahoo Finance (%d tickers)…", len(tickers))
    brut = yf.download(tickers, period=f"{ANNEES_HISTORIQUE}y", auto_adjust=False, actions=False,
                       group_by="ticker", threads=True, progress=False)
    resultat: dict[str, pd.DataFrame] = {}
    if brut is None or brut.empty:
        return resultat
    for t in tickers:
        try:
            df = brut[t] if isinstance(brut.columns, pd.MultiIndex) else brut
            df = df.dropna(how="all")
            if not df.empty:
                resultat[t] = normaliser(df)
        except (KeyError, DonneesIndisponibles) as e:
            log.debug("Groupé : %s absent (%s)", t, e)
    log.info("%d/%d tickers récupérés en groupé", len(resultat), len(tickers))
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


def charger_tradingview_historique(code: str, seances: int = 560) -> pd.DataFrame:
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

    @property
    def periodes_touchees(self) -> list[str]:
        return [p for p, v in self.periodes.items() if v["touche"]]

    @property
    def en_alerte(self) -> bool:
        return bool(self.periodes_touchees)

    @property
    def prioritaire(self) -> bool:
        return all(v["touche"] for v in self.periodes.values() if v["complet"])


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
    r.historique = df["Close"][df.index > df.index[-1] - pd.DateOffset(months=24)]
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
        "perf_indice_3m_pct": None, "perf_relative_3m": None,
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


def _carte(r: Resultat) -> str:
    cls = "card prio" if r.en_alerte and r.prioritaire else "card alerte" if r.en_alerte else "card"
    prio = "<span class='badge ko'>ALERTE PRIORITAIRE</span>" if r.en_alerte and r.prioritaire else ""
    drap = ("<p class='ko'>⚠️ Signaux d'alarme : " + escape(" ; ".join(r.drapeaux)) + "</p>") if r.drapeaux else ""
    crit = "".join(f"<li>{escape(c)}</li>" for c in r.criteres) or "<li>Aucun critère favorable.</li>"
    lect = "".join(f"<li>{escape(l)}</li>" for l in r.lectures)
    return (
        f"<div class='{cls}'><h3>{escape(r.titre.nom)} <span class='muted'>{escape(r.titre.identifiant)} · "
        f"{r.titre.type.upper()} · {r.titre.marche}</span>{prio}</h3>"
        f"<p><b>{fmt_prix(r.cours, r.titre.devise)}</b> <span class='muted'>(clôture du {r.date_cours:%d/%m/%Y})</span>"
        f" &nbsp; {r.verdict} <span class='badge'>score {fmt_num(r.score)}/10</span></p>{drap}"
        f"{_tableau_periodes(r)}<p></p>{_tableau_indicateurs(r)}"
        f"<p><b>Lecture</b></p><ul>{lect}</ul>"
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
        "secteur": r.titre.secteur, "devise": r.titre.devise, "symbole": SYMBOLES.get(r.titre.devise, r.titre.devise),
        "source": r.titre.source, "cours": r.cours, "date": r.date_cours,
        "periodes": r.periodes, "ind": r.ind, "fond": r.fond, "score": r.score, "verdict": r.verdict,
        "criteres": r.criteres, "drapeaux": r.drapeaux, "lectures": r.lectures,
        "alerte": r.en_alerte, "prioritaire": r.en_alerte and r.prioritaire,
        # Historique compact : date de départ + décalages en jours + clôtures
        "h": {"t0": t0, "d": [int((x - t0).days) for x in h.index] if t0 is not None else [],
              "c": [round(float(x), 2 if abs(x) >= 10 else 4) for x in h.to_numpy()]},
    })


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
    data = {
        "genere_le": datetime.now().strftime("%Y-%m-%dT%H:%M"),
        "demo": demo,
        "marge_pct": marge,
        "periodes": [p for p, _ in PERIODES],
        "titres": [resultat_vers_dict(r) for r in resultats],
        "erreurs": [{"nom": t.nom, "id": t.identifiant, "message": m} for t, m in erreurs],
        "glossaire": [{"titre": a, "texte": b} for a, b in GLOSSAIRE],
    }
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
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(user, mdp.replace(" ", ""))
        smtp.sendmail(user, [destinataire], msg.as_string())
    log.info("E-mail envoyé à %s", destinataire)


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
def executer(config: Config, demo: bool) -> tuple[list[Resultat], list[tuple[Titre, str]]]:
    indices: dict[str, pd.DataFrame | None] = {}
    resultats: list[Resultat] = []
    erreurs: list[tuple[Titre, str]] = []
    groupe: dict[str, pd.DataFrame] = {}
    if not demo:
        try:
            groupe = precharger_yahoo([t.ticker for t in config.titres if t.source == "yahoo" and t.ticker])
        except Exception as e:  # noqa: BLE001 — repli titre par titre
            log.warning("Téléchargement groupé impossible (%s), repli titre par titre.", e)
    for i, t in enumerate(config.titres):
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
                fond = charger_fondamentaux(t)
            resultats.append(analyser(t, df, indice, fond, config.marge_pct))
        except DonneesIndisponibles as e:
            log.warning("%s : %s", t.nom, e)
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
    return resultats, erreurs


def main() -> int:
    ap = argparse.ArgumentParser(description="Veille des plus bas boursiers avec alerte e-mail.")
    ap.add_argument("--config", default=str(Path(__file__).with_name("config.yaml")))
    ap.add_argument("--dry-run", action="store_true", help="n'envoie pas l'e-mail, écrit rapport.html")
    ap.add_argument("--demo", action="store_true", help="données fictives, sans connexion (implique --dry-run)")
    ap.add_argument("--sortie", default="rapport.html", help="fichier HTML écrit en --dry-run")
    ap.add_argument("--site", help="dossier où écrire l'appli (app/ + data.json), ex. _site")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    config = charger_config(Path(args.config))
    resultats, erreurs = executer(config, args.demo)
    if not resultats:
        log.error("Aucun titre n'a pu être analysé.")
    html = generer_html(resultats, erreurs, config.marge_pct, config.app_url)
    if args.site:
        ecrire_site(Path(args.site), resultats, erreurs, config.marge_pct, args.demo)
    texte = generer_texte(resultats, erreurs)

    nb_alertes = sum(r.en_alerte for r in resultats)
    nb_prio = sum(r.en_alerte and r.prioritaire for r in resultats)
    if nb_alertes:
        noms = ", ".join(r.titre.nom for r in resultats if r.en_alerte)[:120]
        sujet = f"📉 {nb_alertes} alerte(s) plus bas{f' dont {nb_prio} prioritaire(s)' if nb_prio else ''} — {noms}"
    else:
        sujet = f"Veille bourse {date.today():%d/%m/%Y} — aucune alerte"

    if args.dry_run or args.demo:
        Path(args.sortie).write_text(html, encoding="utf-8")
        print(texte)
        log.info("Rapport écrit dans %s (sujet : %s)", args.sortie, sujet)
        return 0
    if nb_alertes or config.envoyer_sans_alerte:
        try:
            envoyer_email(config.destinataire, sujet, html, texte)
        except Exception as e:  # noqa: BLE001 — l'appli doit être publiée même si l'e-mail échoue
            log.error("Échec de l'envoi de l'e-mail : %s", e)
    else:
        log.info("Aucune alerte, aucun e-mail envoyé (envoyer_recap_sans_alerte: false).")
    return 0 if resultats else 1


if __name__ == "__main__":
    sys.exit(main())
