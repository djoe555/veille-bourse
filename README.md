# Veille Bourse — appli iPhone et alertes e-mail

Du lundi au vendredi, **toutes les 2 heures de 8h à minuit (heure du Maroc)**, le programme :

1. analyse **environ 1 700 titres** : toutes les sociétés cotées à la Bourse de Casablanca, plus de 1 400 actions européennes et américaines (sociétés des grands indices, mises à jour chaque mois) et **123 ETF** parmi les plus connus (dont les ETF éligibles au PEA), répartis par secteur (Tech, Semi-conducteurs, Pétrole & gaz, Nucléaire & uranium, Électricité & renouvelables, Banques, Santé, Luxe & conso, Défense, Auto, Télécoms, Matériaux, BTP, ETF) ;
2. compare le cours actuel aux **plus bas sur 3 mois, 6 mois, 1 an et 2 ans** ;
3. calcule les indicateurs (MM50/MM200, RSI, Bollinger, volume, volatilité, performance comparée au marché ; pour les actions : PER, dividende, dette, croissance), un **score sur 10** et un verdict 🟢 🟡 🔴 ⚪ ;
4. met à jour **l'appli iPhone** (filtres par marché et par secteur, graphique, explication de chaque indicateur) ;
5. t'envoie un **e-mail** quand un titre **passe nouvellement** en alerte (un même titre n'est signalé qu'une fois par 24 h, pour éviter les e-mails à répétition), avec un lien vers l'appli.

## Contenu

| Fichier | Rôle |
|---|---|
| `veille_bourse.py` | Le programme (données, indicateurs, score, e-mail, export pour l'appli) |
| `quant.py` | GJR-GARCH-t, régimes de marché (HMM), taux de change |
| `modele_ml.py` | Prévision par intelligence artificielle (XGBoost) : variables, données externes, entraînement, validation, explications |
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
- **Variations** : sous chaque prix, la variation du jour en %. Dans la fiche, le tableau des variations en devise (DH, €, $…) et en % sur 1 jour, 1 semaine, 1 mois, 3 mois, 6 mois, depuis le 1er janvier, 1 an, 2 ans, 5 ans et 10 ans. Tri possible par plus forte baisse ou hausse du jour.
- **Touche un titre** pour voir son graphique (3M / 6M / 1A / 2A / 3A / 4A / 5A, avec le plus bas en pointillés et les actualités marquées ▼ en bas de la courbe), le tableau des plus bas et plus hauts, la lecture rapide, les indicateurs et le détail du score.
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

**Sentiment de la presse et impact des actualités :**

- chaque article reçoit un **score de −1 à +1** (lexique financier français/anglais, mots forts comptés double, négations gérées) ;
- un **indice de sentiment de −100 à +100** sur 30 jours, pondéré par l'impact et la fraîcheur, avec sa tendance (s'améliore / se dégrade) ;
- la **réaction du cours** après chaque article, le jour même et 5 séances plus tard, et l'impact moyen des bonnes et des mauvaises nouvelles sur le titre ;
- tout est pris en compte dans l'aide à la décision : un indice ≤ −30 compte contre, ≥ +30 pour, et ≤ −50 empêche le verdict « Favorable » ;
- les actualités sont marquées sur le graphique du cours : en glissant le doigt, tu vois le titre et la réaction du cours ;
- l'indice est enregistré chaque jour dans `data/analyses/` (colonne `sentiment_presse`).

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
| `data/previsions/` | Chaque prévision de l'IA (1 semaine, 1 mois, 3 mois) : probabilité de hausse, prix central, fourchette 80 % — pour vérifier après coup |
| `data/gdelt/` | Ton quotidien de la presse mondiale par entreprise (GDELT, depuis 2017) |
| `data/modele_metriques.json` | Précision du modèle mesurée sur l'année de test |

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

## Prévision par intelligence artificielle (XGBoost)

Le fichier `modele_ml.py` fait une prévision à 1 semaine, 1 mois et 3 mois. Elle est **dessinée en violet sur le graphique** du cours : une trajectoire centrale en pointillé et une zone où le cours a 8 chances sur 10 de finir.

- **Un modèle de panel** : un seul modèle par horizon apprend sur les 236 titres et environ 10 ans d'historique, soit plus de 500 000 exemples.
- **Environ 45 variables** :
  - rendements de 1 jour à 1 an ;
  - volatilité et son accélération ;
  - écarts aux moyennes 20, 50 et 200 jours ;
  - RSI et Bollinger ;
  - distance aux plus bas et plus hauts ;
  - volume inhabituel et illiquidité (Amihud) ;
  - performance relative à son marché et bêta.
- **Données externes** (Yahoo Finance), décalées d'une séance pour éviter toute fuite : VIX (peur des marchés), taux américains à 10 ans, pétrole Brent, or, EUR/USD, USD/MAD, S&P 500, Euro Stoxx 50.
- **Sentiment** :
  - le score des articles de la base (moyennes sur 7 et 30 jours) ;
  - le **ton de la presse mondiale GDELT** (65 langues, depuis 2017, moyenne 30 jours et évolution). GDELT est interrogé 15 entreprises par exécution et mis en cache 7 jours.
- **XGBoost** :
  - en régression quantile (10 %, 50 %, 90 %) pour la trajectoire et la fourchette ;
  - en classification pour la probabilité de hausse.
- **Validation walk-forward honnête** : le modèle apprend sur le passé et il est testé sur la **dernière année, jamais vue**. Une purge égale à l'horizon sépare les deux périodes. Les métriques mesurées sont la précision de direction comparée au hasard, l'AUC, l'IC de rang (comme les fonds quantitatifs), la couverture de la fourchette 80 % et l'écart entre le top 20 % et le flop 20 %. Elles sont mesurées par marché et par titre et affichées dans l'onglet **Guide → Fiabilité du modèle**.
- **Explications** : les 3 facteurs qui pèsent le plus pour chaque titre, calculés avec les contributions SHAP.
- **Garde-fou** : l'avis de l'IA n'entre dans l'aide à la décision **que si**, sur ce marché, elle a battu le hasard pendant l'année de test (AUC ≥ 0,55, au moins 2 points de mieux que le hasard, IC > 0,02). Sinon, il est seulement affiché, à titre indicatif.
- **Rythme** : ré-entraînement une fois par jour, en 2 à 4 minutes. Les modèles sont gardés dans le cache GitHub (dossier `modeles/`, non versionné). Les prévisions sont recalculées toutes les 2 h.

> En bourse, 53 à 56 % de bonnes directions, c'est déjà un très bon résultat. Un outil qui annonce 80 % de précision se trompe ou triche. C'est pour cela que la précision affichée est mesurée sur des données que le modèle n'a jamais vues.

```sql
-- Vérifier après coup les prévisions de l'IA à 1 mois
SELECT p.date, p.nom, p.cours, p.prix_median, c.cloture AS cours_reel, p.prix_bas_80, p.prix_haut_80
FROM previsions p JOIN cours c ON c.id = p.id AND c.date = p.date_cible
WHERE p.horizon = '1 mois' ORDER BY p.date DESC;
```

## Outils de trading quantitatif

Ces outils sont dans `quant.py` pour la partie Python. Les calculs interactifs tournent dans l'appli.

### Simulateur de trade (fiche de chaque titre)

- **Volatilité** : un GJR-GARCH(1,1) à loi de Student est estimé chaque jour, en parallèle, par maximum de vraisemblance sur environ 6 ans de séances. Il capte 3 choses :
  - la volatilité qui varie dans le temps ;
  - l'effet de levier (une baisse agite plus qu'une hausse) ;
  - les queues épaisses (les gros chocs sont plus fréquents qu'avec une loi normale).
- **Simulation** : 5 000 trajectoires en simulation historique filtrée. Chaque séance simulée rejoue un des 750 vrais chocs récents du titre, remis à l'échelle de la volatilité prévue. Pour Casablanca, les seuils de ±10 % par séance sont respectés.
- **Triple barrière** : on calcule la probabilité de toucher l'objectif d'abord, le stop d'abord, ou aucun des deux avant l'échéance. On en tire l'espérance après frais, le gain et la perte moyens, la durée et la CVaR 95 %.
- **Taille de position** : on retient la plus prudente de deux limites :
  - le demi-Kelly (maximum de E[log(1 + f·R)] sur les scénarios), réduit selon le régime de marché ;
  - la contrainte de CVaR (la perte des 5 % pires cas reste sous la perte maximale acceptée).

### Régimes de marché (onglet Portefeuille et Guide)

Un modèle de Markov caché gaussien à 3 états (calme, nerveux, crise) est estimé par Baum-Welch sur 10 ans de l'indice équipondéré de chaque marché. Les probabilités sont filtrées, sans regarder le futur. Pour chaque régime, l'appli affiche :
- la durée moyenne ;
- la probabilité de crise dans 1 mois ;
- le comportement historique du marché le mois suivant.

### Portefeuille optimisé (onglet Portefeuille)

1. Les cours sont convertis dans la devise choisie (EUR ou MAD) avec les taux EUR/USD et EUR/MAD.
2. La covariance est estimée par Ledoit-Wolf.
3. La Hierarchical Risk Parity (López de Prado) répartit le risque entre groupes de titres qui se ressemblent.
4. Black-Litterman prend la répartition HRP comme point de départ et l'ajuste avec les avis XGBoost, chacun avec une confiance tirée de l'AUC mesurée sur son marché.
5. Une optimisation moyenne-variance (long uniquement, plafond par titre) est ensuite mélangée à 50/50 avec HRP, pour plus de robustesse.

L'appli affiche :
- les contributions au risque ;
- la CVaR sur 1 mois ;
- la pire chute sur 2 ans ;
- le ratio de diversification ;
- le nombre d'actions à acheter ;
- la part à garder en liquidités selon les régimes.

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

- **Bourse de Casablanca** : les cours viennent de TradingView (historique et séance), avec la base de données en secours. Si la source change, les titres marocains restent analysés à partir de la base. Autre secours possible : `fichier: mon_titre.csv`.
- **Prévisions IA** : ce sont des probabilités, pas des certitudes. Le sentiment de la base n'existe que depuis le début de la collecte ; avant cette date, le modèle s'appuie sur GDELT.
- **ETF américains** (SPY, QQQ, URA…) : en général **non achetables** par un particulier résidant en France (réglementation PRIIPs). Ils sont là pour suivre les tendances. Pour investir, utilise les ETF UCITS de la liste (Amundi, iShares, Vanguard).
- **Cotations à Londres** (BP, AstraZeneca, Rolls-Royce, BAE, Unilever) : prix en **pence** (« p »).
- Les tickers ont été choisis avec soin mais pas vérifiés en direct. Un ticker invalide apparaît en bas de l'onglet *Tous* (« non analysés ») ; il suffit de le corriger dans `config.yaml`.
- Données Yahoo Finance pouvant avoir un léger retard ou des erreurs ponctuelles.
- **Ce n'est pas un conseil en investissement.** Un plus bas peut être suivi d'une nouvelle baisse.

## Profils d'entreprise (onglet « Profil » de chaque fiche)

`profils.py` récupère pour chaque titre :
- **Wikipédia (français)** : le résumé et les sections « Activités », « Filiales », « Produits »…
- **Yahoo Finance** (Europe, USA, ETF) : l'identité (secteur, industrie, siège, effectif, dirigeant, site web) et les chiffres clés (capitalisation, chiffre d'affaires, résultat, marges, ROE, dette, PER, dividende, bêta). Pour les ETF : gestionnaire, encours et frais.
- **TradingView** (Maroc) : capitalisation, chiffre d'affaires, résultat net, PER, dividende, ROE, cours/valeur comptable.

Les profils sont gardés 30 jours dans `data/profils/` et rafraîchis par lots de 80. Si Wikipédia se trompe d'article, ajoute `wiki: "Titre exact de l'article"` au titre dans `config.yaml`.

## Organisation de l'appli

- **Accueil** : marchés du jour (variation moyenne et régime), mon portefeuille, alertes, opportunités, avis de l'IA, plus fortes hausses et baisses, actualités à fort impact.
- **Alertes** et **Marchés** : listes avec recherche, filtres et tris. La position dans la liste est retrouvée au retour d'une fiche.
- **Fiche d'un titre** : un en-tête fixe (nom, cours, variation) et six sous-pages : Aperçu, Profil, Analyse, IA & Trading, Actualités, Carnet d'ordres (Maroc).
- **Portefeuille** : optimisation et régimes.
- **Guide** : explications et fiabilité du modèle.

## Univers élargi (environ 1 580 titres)

En plus des titres de `config.yaml` (les 80 sociétés marocaines, les ETF et les favoris), `univers.py` ajoute toutes les sociétés des grands indices.
- **Indices** : S&P 500, S&P MidCap 400, CAC 40, SBF 120, CAC Mid 60, DAX, MDAX, FTSE 100, AEX, AMX, IBEX 35, FTSE MIB, SMI, SMIM, OMX Stockholm 30, OBX, OMX Copenhague 25, OMX Helsinki 25, BEL 20, PSI, ATX, Euro Stoxx 50.
- **Liste** : les compositions sont lues sur Wikipédia (en français pour SBF 120 et CAC Mid 60). Chaque ticker est vérifié sur Yahoo, et la liste est reconstruite chaque mois dans `data/univers.csv`.
- **Historique** : il est gardé dans le cache GitHub (`cache/historique.parquet`). Chaque passage ne télécharge que les dernières séances. Si un ajustement est détecté (division d'action…), l'historique complet est rechargé.
- **Fondamentaux** : ils sont lus dans les profils mis en cache. Le PER est recalculé avec le cours du jour.
- **Actualités** : elles sont collectées pour les titres de `config.yaml` et les 40 meilleures alertes de l'univers.
- **Base Git** (CSV et DuckDB) : elle garde l'historique détaillé des titres de `config.yaml`.
- **E-mail** : il contient les titres de `portefeuille:` (dans `config.yaml`) et les 15 meilleures alertes du jour (`email.top_alertes`).
- **Appli** : `data.json` est une liste légère. Le détail de chaque titre est dans `titres/<id>.json`, chargé à l'ouverture de la fiche. Les listes s'affichent par pages de 100, avec des filtres par pays, par indice et « ⭐ Mes titres suivis ».
