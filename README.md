# Veille Bourse — appli iPhone et alertes e-mail

Chaque soir de semaine, après la clôture des marchés, le programme :

1. analyse **178 titres** : 20 actions marocaines, 77 européennes, 64 américaines et 17 ETF, répartis par secteur (Tech, Semi-conducteurs, Pétrole & gaz, Nucléaire & uranium, Électricité & renouvelables, Banques, Santé, Luxe & conso, Défense, Auto, Télécoms, Matériaux, BTP, ETF) ;
2. compare le cours actuel aux **plus bas sur 3 mois, 6 mois, 1 an et 2 ans** ;
3. calcule les indicateurs (MM50/MM200, RSI, Bollinger, volume, volatilité, performance comparée au marché ; pour les actions : PER, dividende, dette, croissance), un **score sur 10** et un verdict 🟢 🟡 🔴 ⚪ ;
4. met à jour **l'appli iPhone** (filtres par marché et par secteur, graphique, explication de chaque indicateur) ;
5. t'envoie un **e-mail** quand des titres sont proches de leurs plus bas, avec un lien vers l'appli.

## Contenu

| Fichier | Rôle |
|---|---|
| `veille_bourse.py` | Le programme (données, indicateurs, score, e-mail, export pour l'appli) |
| `config.yaml` | Les 178 titres, l'adresse e-mail, la marge d'alerte, l'adresse de l'appli |
| `app/` | L'appli web installable sur iPhone (`index.html`, icônes, manifest, mode hors ligne) |
| `requirements.txt` | Bibliothèques Python |
| `.github/workflows/veille_bourse.yml` | Lancement automatique chaque soir et publication de l'appli |

## Installation (environ 15 minutes, gratuit)

### 1. Mot de passe d'application Gmail

1. Active la validation en deux étapes sur ton compte Google.
2. Va sur https://myaccount.google.com/apppasswords et crée un mot de passe nommé « Veille Bourse ».
3. Note les 16 caractères.

### 2. Dépôt GitHub

1. Crée un compte sur github.com si tu n'en as pas.
2. Crée un nouveau dépôt nommé par exemple `veille-bourse`, en **Public**. GitHub Pages est gratuit pour les dépôts publics. Le dépôt ne contient que des cours de bourse publics ; ton mot de passe reste caché dans les « Secrets ».
3. Envoie tous les fichiers dans le dépôt (bouton *Add file → Upload files*), en gardant les dossiers `app/` et `.github/workflows/`.

### 3. Secrets et publication

1. *Settings → Secrets and variables → Actions → New repository secret* :
   - `GMAIL_USER` : ton adresse Gmail ;
   - `GMAIL_APP_PASSWORD` : le mot de passe de 16 caractères.
2. *Settings → Pages → Build and deployment → Source* : choisis **GitHub Actions**.
3. Onglet *Actions → Veille des plus bas boursiers → Run workflow*. Le premier lancement prend 3 à 5 minutes.
4. À la fin, l'adresse de l'appli s'affiche, sous la forme `https://ton-pseudo.github.io/veille-bourse/`. Colle-la dans `app_url` de `config.yaml` pour que l'e-mail contienne le lien.

### 4. Installer l'appli sur l'iPhone

1. Ouvre l'adresse de l'appli dans **Safari** (pas Chrome).
2. Appuie sur le bouton **Partager** (carré avec une flèche vers le haut).
3. Choisis **« Sur l'écran d'accueil »**, puis **Ajouter**.

L'icône « Veille Bourse » apparaît sur l'écran d'accueil. Elle s'ouvre en plein écran comme une vraie appli, et les dernières données restent consultables sans réseau.

## Utiliser l'appli

- **🔔 Alertes** : les titres proches d'un plus bas, triés par score.
- **📋 Tous** : les 178 titres, avec filtres Maroc / Europe / USA / ETF, par secteur, et recherche.
- **Tri** : score, proche du plus bas sur 1 an ou 3 mois, plus forte baisse, RSI le plus bas, nom.
- **Les 4 points** sous le prix : plus bas 3M · 6M · 1A · 2A. Rouge = atteint. ‼️ = alerte prioritaire (toutes les périodes).
- **Touche un titre** pour voir son graphique (3M / 6M / 1A / 2A, avec le plus bas en pointillés), le tableau des plus bas et plus hauts, la lecture rapide, les indicateurs et le détail du score.
- **Touche un indicateur** (ou un « i ») pour lire son explication. L'onglet **📘 Guide** les regroupe toutes.

## Modifier la liste des titres

Dans `config.yaml`, une ligne = un titre :

```yaml
- { nom: Air Liquide, ticker: AI.PA, secteur: Matériaux & mines, marche: EU, devise: EUR }
- { nom: Attijariwafa bank, isin: MA0000012445, secteur: Banques & assurance, marche: MA, devise: MAD }
- { nom: Mon ETF, ticker: CW8.PA, type: etf, secteur: ETF Monde & pays, marche: EU, devise: EUR }
```

- `ticker` : code Yahoo Finance (à chercher sur fr.finance.yahoo.com par nom ou ISIN). `isin` : action marocaine.
- Si le secteur contient une virgule, mets-le entre guillemets.
- Supprime une ligne, ou mets un `#` devant, pour retirer un titre.

## Tester sur ton PC

```bash
pip install -r requirements.txt
python veille_bourse.py --demo --site _site              # données fictives, sans internet
python veille_bourse.py --dry-run --site _site           # vraies données, sans e-mail
cd _site && python -m http.server 8000                   # puis http://localhost:8000
```

## Réglages (`config.yaml`)

- `marge_pct: 3.0` : alerte quand le cours est à moins de 3 % au-dessus d'un plus bas.
- `envoyer_recap_sans_alerte: false` : e-mail uniquement les jours où il y a une alerte. Mets `true` pour un e-mail tous les soirs.

## Score sur 10

| Famille | Points | Critères |
|---|---|---|
| Prix bas | 3 | Plus bas 3 mois (+0,5), 6 mois (+0,5), 1 an (+1), 2 ans (+1) |
| Survente | 2 | RSI < 30 (+1,5) ou < 40 (+0,75) ; sous la bande de Bollinger basse (+0,5) |
| Tendance / retournement | 2 | MM50 > MM200 (+1) ; RSI qui remonte (+0,5) ; gros volume près d'un plus bas (+0,5) |
| Comportement vs marché | 1 | Baisse proche de l'indice (+1) ; sous-performance de 10 à 20 points (+0,5) |
| Fondamentaux (actions) | 2 | PER entre 0 et 20, dette/FP < 1, CA en hausse, bénéfices en hausse (+0,5 chacun) |

Quand une famille n'est pas disponible (ETF, actions marocaines), le score est ramené sur 10 avec les autres.
**🔴 Prudence** = proche d'un plus bas MAIS avec un signal d'alarme : pertes, bénéfices en baisse de plus de 20 %, dette/FP > 2,5, ou sous-performance de plus de 20 points par rapport au marché.

## Limites à connaître

- **Bourse de Casablanca** : les cours viennent de l'API publique non officielle de Medias24. Si elle change, les titres marocains passent en « non analysés » sans bloquer le reste. Solution de secours : `fichier: mon_titre.csv`.
- **ETF américains** (SPY, QQQ, URA…) : en général **non achetables** par un particulier résidant en France (réglementation PRIIPs). Ils sont là pour suivre les tendances. Pour investir, utilise les ETF UCITS de la liste (Amundi, iShares, Vanguard).
- **Cotations à Londres** (BP, AstraZeneca, Rolls-Royce, BAE, Unilever) : prix en **pence** (« p »).
- Les tickers ont été choisis avec soin mais pas vérifiés en direct. Un ticker invalide apparaît en bas de l'onglet *Tous* (« non analysés ») ; il suffit de le corriger dans `config.yaml`.
- Données Yahoo Finance pouvant avoir un léger retard ou des erreurs ponctuelles.
- **Ce n'est pas un conseil en investissement.** Un plus bas peut être suivi d'une nouvelle baisse.
