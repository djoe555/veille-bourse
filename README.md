# Veille Bourse — appli iPhone et alertes e-mail

Du lundi au vendredi, **toutes les 2 heures de 8h à minuit (heure du Maroc)**, le programme :

1. analyse **236 titres** : les **78 sociétés cotées à la Bourse de Casablanca**, 77 actions européennes, 64 américaines et 17 ETF, répartis par secteur (Tech, Semi-conducteurs, Pétrole & gaz, Nucléaire & uranium, Électricité & renouvelables, Banques, Santé, Luxe & conso, Défense, Auto, Télécoms, Matériaux, BTP, ETF) ;
2. compare le cours actuel aux **plus bas sur 3 mois, 6 mois, 1 an et 2 ans** ;
3. calcule les indicateurs (MM50/MM200, RSI, Bollinger, volume, volatilité, performance comparée au marché ; pour les actions : PER, dividende, dette, croissance), un **score sur 10** et un verdict 🟢 🟡 🔴 ⚪ ;
4. met à jour **l'appli iPhone** (filtres par marché et par secteur, graphique, explication de chaque indicateur) ;
5. t'envoie un **e-mail** quand un titre **passe nouvellement** en alerte (un même titre n'est signalé qu'une fois par 24 h, pour éviter les e-mails à répétition), avec un lien vers l'appli.

## Contenu

| Fichier | Rôle |
|---|---|
| `veille_bourse.py` | Le programme (données, indicateurs, score, e-mail, export pour l'appli) |
| `config.yaml` | Les 236 titres, l'adresse e-mail, la marge d'alerte, l'adresse de l'appli |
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
- **📋 Tous** : les 236 titres, avec filtres Maroc / Europe / USA / ETF, par secteur, et recherche.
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

## Aide à la décision (probabilités historiques)

Pour chaque titre, le programme cherche, dans ses **~10 dernières années**, les jours où il était dans la même situation qu'aujourd'hui. Il compare trois critères : la distance au plus bas sur 1 an (par tranches), le RSI à ± 10 points près, et le sens de la tendance longue (MM50 au-dessus ou en dessous de la MM200). Il regarde ensuite ce que le cours a fait **1, 3 et 6 mois plus tard** :

- **probabilité de hausse**, comparée à la probabilité « en temps normal » (si la situation ne fait pas mieux que le hasard, ce n'est pas un signal) ;
- **gain médian** et **scénario défavorable** (résultat des 10 % de cas les pires) ;
- **acheter maintenant ou attendre** : part des cas où le cours a encore baissé d'au moins 5 % dans les 3 mois ;
- **nombre d'épisodes** indépendants : des jours qui se suivent comptent pour un seul épisode. En dessous de 5 épisodes, la confiance est faible.

Une synthèse **Favorable / Neutre / Défavorable** est ensuite affichée, avec la liste des arguments pour et contre.

## Actualités des entreprises

Chaque soir, le programme récupère sur Google Actualités les articles des **60 derniers jours** qui citent l'entreprise dans leur titre. Il ne garde que ceux des **sources de presse économique reconnues** : Médias24, L'Economiste, Boursenews, Le360, La Vie éco, Challenge, Les Echos, Investir, Boursorama, Zonebourse, Reuters, Bloomberg, FT, WSJ, CNBC… Les blogs, les sites inconnus et les doublons sont écartés.

- **Thèmes :** 💰 résultats · 🏦 dette & notation · 💳 crédit bancaire (créances en souffrance, coût du risque…) · 💵 dividende & capital · 🤝 opérations · 📝 activité & contrats · 🎯 analystes · ⚖️ juridique & régulation · 👔 direction · ⚠️ risques.
- **Ton** (🟢 / 🔴 / ⚪) et **impact « fort »** pour les thèmes qui font bouger un cours. Le ton tient compte des indicateurs « mauvais quand ils montent » : une hausse des créances en souffrance ou de l'endettement compte comme négative.
- Les actualités fortes des 30 derniers jours entrent dans l'**aide à la décision**. Une actualité négative forte de moins de 2 semaines empêche le verdict « Favorable ».
- Tout est enregistré dans `data/actualites/`. Pour ne pas être bloqué par Google Actualités, la collecte se fait au plus toutes les ~4 h ; entre-temps, l'appli utilise les articles déjà enregistrés.

Le classement se fait par mots-clés : il repère bien les sujets, mais lis toujours le titre avant de décider. Si une entreprise a peu de résultats ou des articles hors sujet, ajuste `recherche` et `alias` dans `config.yaml`.

## Carnet d'ordres (Maroc)

Pendant la séance, environ toutes les heures de 10h à 15h (heure du Maroc), le programme relève pour chaque action marocaine le **meilleur prix acheteur**, le **meilleur prix vendeur**, l'écart entre les deux, le dernier cours et le volume. L'appli affiche le dernier relevé et les **moyennes par jour**.

- **Historique par jour** (table `data/carnet_jour/`), pour chaque action marocaine :
  - prix acheteur moyen, prix vendeur moyen, écart moyen, prix moyen ;
  - **quantité totale échangée** (réelle) et valeur échangée estimée.

  Les jours avec relevés réels sont marqués ✓. Les jours passés (≈) sont **estimés** à partir des plus hauts et plus bas (méthode de Corwin-Schultz), car aucune source gratuite ne fournit l'historique des prix acheteur et vendeur. Chaque nouveau jour de relevés remplace l'estimation par les vraies moyennes.
- La source est TradingView, qui ne donne que les meilleures limites, pas toute la profondeur du carnet.
- La Bourse de Casablanca et BMCE Capital Bourse bloquent les serveurs GitHub.
- GitHub peut décaler les lancements planifiés de quelques minutes.

## Base de données

Tout est conservé dans le dossier `data/` du dépôt, mis à jour automatiquement :

| Dossier | Contenu |
|---|---|
| `data/cours/` | Cours journaliers de chaque titre : clôture, plus bas, plus haut, volume (jusqu'à 10 ans) |
| `data/analyses/` | Chaque soir : écarts aux plus bas, RSI, MM, score, probabilités, décision, alerte |
| `data/carnet/` | Relevés du carnet d'ordres Maroc pendant la séance |
| `data/carnet_jour/` | Par jour et par action marocaine : achat / vente moyens, écart, quantité totale (✓ réel ou ≈ estimé) |
| `data/actualites/` | Articles de presse par entreprise : thème, ton, impact, source, lien |

Les données sont rangées en un fichier CSV par mois. Ces fichiers restent petits, donc le dépôt ne grossit presque pas, et DuckDB les lit directement. Si une source tombe un jour, le programme reprend l'historique depuis cette base.

Pour avoir un fichier **DuckDB** sur ton PC :

```bash
git clone https://github.com/djoe555/veille-bourse.git && cd veille-bourse
pip install -r requirements.txt duckdb
python veille_bourse.py --duckdb veille.duckdb
duckdb veille.duckdb
```

Exemples de requêtes :

```sql
-- Les titres « Favorable » du jour, par probabilité de hausse à 3 mois
SELECT nom, cours, proba_hausse_3mois, gain_median_3mois_pct, confiance
FROM analyses WHERE date = (SELECT max(date) FROM analyses) AND decision = 'Favorable'
ORDER BY proba_hausse_3mois DESC;

-- Historique par jour pour Attijariwafa : achat / vente moyens, écart, quantité
SELECT date, source, achat_moyen, vente_moyenne, ecart_moyen_pct, quantite_totale
FROM carnet_jour WHERE id = 'ATW' ORDER BY date DESC LIMIT 30;
```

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
