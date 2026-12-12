# Ingestion Fission sur 113 millions : exploration sous 4 Go — 6 décembre 2026

La passe **graphe + masque exact**, sous 4 Go, mesure **296,47 vecteurs/s** avec recherche simultanée, ACK et attente finale des scissions inclus. Son p95 servi est **401,42 ms** ; le recall dense@10 à poids égal par requête observée est **98,9062 %** (64/64 requêtes distinctes). Les objectifs simultanés sont **non tous atteints**. Le succès de l’audit d’intégrité ne vaut pas succès des objectifs.

## Périmètre

La base figée **113 520 750 vecteurs, 1 024 dimensions**, et ses vecteurs existants sont réutilisés en lecture seule. Deux couches live nouvelles reçoivent chacune **65 536 IDs nouveaux**, avec les vecteurs du même préfixe et les mêmes métadonnées. Cette expérience mesure 131 072 ajouts ; elle ne réingère pas les 113 millions. **L’objectif d’un milliard de vecteurs sous 4 Go reste non validé.**

Ordre gelé : **graphe seul puis graphe + masque exact**. Une seule passe par mode : comparaison exploratoire, sans répétition ABBA ni intervalle de confiance. Les deux modes 2 Go proviennent de l’ABBA séparé exhaustif / graphe / graphe / exhaustif, avec deux passes de 65 536 ajouts par mode. Ces mesures 2 Go sont conservées et ne sont pas rebaptisées mesures 4 Go.

Chaque passe 4 Go utilise un cgroup neuf plafonné à **4 000 000 000 octets**, sans swap, CPU 5/6 ; un producteur sans temporisation, commits de 256 lignes, un lecteur continu et le worker de scission. Recherche **12 288 probes / rerank 400**, un contexte de recherche budgété à 1 Go, O_DIRECT vectoriel, filtres catégorie et date synthétiques identiques. Les 16 requêtes d’échauffement sont exclues des mesures servies. Aucun réglage sur la validation courante. Le cache reste retenu pendant chaque passe après demandes d’éviction préalables.

Le réglage 12 288/400 est hérité de la calibration précédente sur 16 requêtes : son meilleur recall était **96,875 %**, sans succès conjoint 98 % / p95 inférieur à 400 ms. Il correspond au choix de repli prévu avant validation ; les résultats du panel de validation ne changent pas ce constat de calibration.

Profil du graphe conservé : degré 32 / build_ef 192 / ef 128, choisi lors du préflight 2 Go et non retouché. Sa construction est faite avant les recherches, chronométrée séparément et incluse dans le même cgroup. Le masque exact de **14 190 096 octets par contexte** remplace les tests répétés d’éligibilité figée ; il conserve les mêmes prédicats et exclusions de versions remplacées. Sa construction à chaque requête est **incluse dans la latence servie**. Le verrou de lecture existant reste en place.

[Protocole 4 Go](fission-live-4gb-113m-20261206/protocol.json) ; [audit final 4 Go](fission-live-4gb-113m-20261206/independent-comparison-audit.json) ; [audit final ABBA 2 Go](fission-live-4gb-113m-20261206/prior-2gb/independent-comparison-audit.json).

## Résultats simultanés

Les requêtes primaires commencent dans l’intervalle monotone réel **[début producteur, dernier ACK)**. Le flag hérité « writer actif » ne définit pas ce groupe. Le recall macro donne le même poids à chaque ID de requête observé ; le recall par appel dépend du nombre de répétitions. La couverture 64/64 est affichée séparément.

| Configuration | Débit ACK | ACK + scissions, primaire | Avec construction amortie | Recall macro | Recall par appel | Appels / IDs | Médiane / p95 servis |
|---|---:|---:|---:|---:|---:|---:|---:|
| Exhaustif, 2 Go, 2 passes | 89,05 v/s | 89,05 v/s | 89,05 v/s | 98,9062 % | 98,9184 % | 2635 / 64 | 555,11 / 649,23 ms |
| Graphe, 2 Go, 2 passes | 170,06 v/s | 169,69 v/s | 113,61 v/s | 98,9062 % | 98,9203 % | 1380 / 64 | 554,50 / 651,00 ms |
| Graphe, 4 Go, 1 passe | 173,91 v/s | 173,40 v/s | 115,29 v/s | 98,9062 % | 98,9217 % | 677 / 64 | 554,01 / 646,36 ms |
| Graphe + masque, 4 Go, 1 passe | 296,47 v/s | 296,47 v/s | 157,17 v/s | 98,9062 % | 98,9343 % | 685 / 64 | 312,69 / 401,42 ms |

Pour l’ABBA 2 Go, les débits sont calculés par nombre total de vecteurs / somme des durées, et les distributions sont regroupées depuis les appels bruts : aucune moyenne arithmétique de débits ou de p95. La colonne avec construction amortie ajoute la préparation du graphe à ACK + scissions, sans inclure ouverture, échauffement, oracles, hash ou éviction. Le p95 utilise le rang supérieur ceil(0,95 × N).

Le rapport de débit observé masque / graphe seul sous 4 Go est **1,710×**. La différence entre graphe 2 Go et graphe 4 Go explore le plafond mémoire, mais les campagnes ne sont pas entrelacées ; elle ne démontre pas à elle seule une causalité indépendante des variations entre passes.

| Passe 4 Go | ACK + scissions | Débit | Construction graphe | Ouverture | Appels simultanés / IDs | p95 servi |
|---|---:|---:|---:|---:|---:|---:|
| run1-graph-only | 377,96 s | 173,40 v/s | 190,48 s | 1,15 s | 677 / 64 | 646,36 ms |
| run2-graph-mask | 221,06 s | 296,47 v/s | 195,91 s | 1,15 s | 685 / 64 | 401,42 ms |

Les appels après le dernier ACK peuvent recouvrir l’attente des scissions et restent séparés :

| Passe 4 Go | Appels après ACK | Médiane / p95 après ACK |
|---|---:|---:|
| run1-graph-only | 26 | 570,32 / 656,39 ms |
| run2-graph-mask | 18 | 313,88 / 355,94 ms |

## Coûts natifs et mémoire

| Passe 4 Go | Normalisation | Routage figé | Append natif | Routage / temps ACK | Append / temps ACK |
|---|---:|---:|---:|---:|---:|
| run1-graph-only | 0,16 s | 23,25 s | 350,03 s | 6,1703 % | 92,8845 % |
| run2-graph-mask | 0,16 s | 24,08 s | 193,38 s | 10,8944 % | 87,4806 % |

Append comprend encodage, attente des verrous, écritures, fsync et publication ; ce compteur ne mesure pas uniquement l’attente des lecteurs. Les scissions en arrière-plan ne sont pas un temps à additionner à ces durées.

Après échauffement, les compteurs du masque couvrent **704 requêtes** (appels simultanés et après ACK) : **1,39 s** de construction cumulée, soit **1,98 ms/appel** en moyenne, déjà dans les latences ci-dessus ; **9 631 895 460** tests de bits. Aucun fallback budgétaire ni test Roaring du chemin figé n’est observé sur ce panel. Les compteurs cumulés et leur monotonie sont vérifiés sur les lignes brutes ; ils ne sont pas une mesure de toute la préparation des filtres.

| Configuration | Pic RSS ingestion | Pic cgroup ingestion, cache compris |
|---|---:|---:|
| Exhaustif, 2 Go, 2 passes | 403 841 024 octets | 1 999 998 976 octets |
| Graphe, 2 Go, 2 passes | 433 164 288 octets | 1 999 998 976 octets |
| Graphe, 4 Go, 1 passe | 432 922 624 octets | 2 308 472 832 octets |
| Graphe + masque, 4 Go, 1 passe | 447 492 096 octets | 2 321 584 128 octets |

Les pics cgroup kernel incluent cache, ouverture et préparation du graphe. Le pic RSS seul ne représente pas la RAM totale. Aucun OOM ni swap n’est observé dans les preuves auditées. Le budget de contexte 1 Go n’est pas le plafond du processus entier.

Sur **toutes les phases 4 Go auditées**, contrôles hors mesure, CRUD, reprise et comparaison finale compris, le maximum cgroup atteint **3 010 707 456 octets** et le maximum RSS **459 206 656 octets**. Ces maxima sont distincts des seuls pics d’ingestion ci-dessus.

| Objectif simultané sous 4 Go | Graphe seul | Graphe + masque |
|---|---|---|
| Débit > 1 000 vecteurs/s, scissions comprises | non atteint | non atteint |
| p95 servi < 400 ms | non atteint | non atteint |
| 64 requêtes distinctes couvertes | atteint | atteint |
| Recall dense@10 macro ≥ 98 % | atteint | atteint |
| Pic cgroup ≤ 4 Go, cache compris | atteint | atteint |
| Aucun OOM ni swap | atteint | atteint |

## Goulot observé et suites proposées

| Mode 4 Go | Scoring figé moyen | Soumission / attente IO figée moyenne | Octets demandés moyens par appel |
|---|---:|---:|---:|
| graph-only | 478,64 ms | 41,48 ms | 1 033 843 813 |
| graph-mask | 90,58 ms | 193,38 ms | 1 033 889 394 |

Ces moyennes sont recalculées depuis les requêtes commençant pendant les écritures. Le pipeline recouvre IO et scoring : réduire le scoring rend davantage d’attente IO visible, sans démontrer une hausse du trafic disque. Le compteur d’octets décrit les demandes enregistrées, pas le trafic physique total. Les attentes du writer restent à instrumenter séparément.

Le plafond de 4 Go seul apporte peu sur cette comparaison. Une piste de code à qualifier consiste à capturer les résultats live exacts et l’éligibilité figée sous verrou, puis à parcourir la base immuable après libération du verrou. La revue propose un tampon dédié de 3 200 octets pour au plus 400 couples ID/score live ; elle conserve les deux budgets actuels de rerank, jusqu’à 400 frozen et 400 live, puis la fusion finale bornée à 400. Aucun pointeur ni offset live ne doit survivre à la libération. Les modes non couverts garderaient le chemin verrouillé. **Cette proposition n’est ni implémentée ni mesurée par la campagne.**

Une autre expérience pourrait augmenter la fenêtre et les buffers IO : la fenêtre courante vaut 64 et l’API accepte 256 ; la cible ordinaire des buffers est 8 Mio chacun, extensible pour une grande cellule. Relever seulement le budget mémoire ne grossit pas cette cible. Des commits plus grands exigeraient aussi de revoir les bornes natives et le scratch de scission ; augmenter naïvement le lot Python ne suffit pas. Aucune de ces pistes ne constitue une promesse de 1 000 vecteurs/s.

[Analyse des traces et limites des compteurs](fission-live-4gb-113m-20261206/post-ingestion-bottleneck-review.json) ; [Revue de la capture cohérente par requête](fission-live-4gb-113m-20261206/query-snapshot-design-review.json).


## Suppressions, modifications et égalité exacte

La passe graphe + masque est prolongée par **94 opérations** avec recherches simultanées ; **105 appels** recouvrent une écriture. Vecteurs, catégories, dates, reçus idempotents, suppressions répétées et snapshots sont contrôlés. Le processus reçoit SIGKILL après ACK et création d’une queue post-checkpoint ; cette interruption volontaire est distincte d’un OOM.

La réouverture contrôle 64 requêtes de panel et préserve les états acquittés et les reçus. Les contrôles ANN indépendants sans allowed_ids retrouvent **16/16 survivants** et **8/8 suppressions absentes**. Les 24 self-queries portent sur la base, les ajouts de la passe et les ajouts CRUD ; elles ne remplacent ni le recall du panel ni le test de p95 400 ms.

| Phase distincte des passes d’ingestion | Appels | Recall par appel | Médiane / p95 |
|---|---:|---:|---:|
| CRUD | 108 | 99,0741 % | 320,98 / 377,74 ms |
| Reprise après SIGKILL | 64 | 98,9062 % | 314,50 / 391,80 ms |
| Self-queries ANN des cibles | 24 | non mesuré sur le panel | 343,22 / 376,70 ms |

Après ces mutations et leur reprise, les deux bibliothèques sont aussi comparées sur **la même couche live drainée**, dans des processus séparés : 64 requêtes de validation et 24 requêtes CRUD. Le contrôle exige les mêmes IDs et les mêmes bits float32 de scores, avec SHA du journal et compteurs logiques inchangés. Cette égalité stricte ne dépend pas de deux dispositions Fission indépendantes. Ce diagnostic, sans construction du graphe, est hors latences servies et hors débit d’ingestion.

[Comparaison exacte après CRUD](fission-live-4gb-113m-20261206/same-snapshot/report.json) ; [CRUD avant SIGKILL](fission-live-4gb-113m-20261206/runs/run2-graph-mask/mutations/ready.json) ; [reprise](fission-live-4gb-113m-20261206/runs/run2-graph-mask/mutations/recovery/report.json) ; [ANN après reprise](fission-live-4gb-113m-20261206/runs/run2-graph-mask/ann-crud/report.json).

La comparaison descriptive entre couches indépendantes trouve 58 paires d’appels sur 55 IDs de requête à compteurs logiques concordants. Ces couches peuvent avoir des dispositions asynchrones différentes ; seul le contrôle de même couche ci-dessus établit l’égalité exacte entre bibliothèques.

## Diagnostic 2 Go séparé sans lecteur

Une nouvelle couche reçoit 65536 ajouts avec graphe, **sans recherche simultanée** : **2 215,92 v/s** ACK + scissions, **299,05 v/s** avec construction amortie. Routage : 22,55 s ; append : 3,60 s. Cette passe reste sous 2 Go et ne fournit ni recall, ni latence de recherche, ni qualification du débit simultané. Elle est présentée séparément, sans être agrégée aux quatre configurations de la table principale.

[Rapport sans lecteur](fission-live-4gb-113m-20261206/prior-2gb/isolated-write/ingestion/report.json) ; [audit du journal](fission-live-4gb-113m-20261206/prior-2gb/isolated-write/ingestion/journal-audit.json).

## Provenance et limites

Graphe seul (2 et 4 Go) : bibliothèque `eb817fbe46c7ee8eb5464ae994d86ccfe357b2f700ff32445a90e339b200978a`. Graphe + masque : `0ad97c2222ae2286f28dba51c0698954d1f45b6dee7e4cbe7fcc46f3294bd79a`. Le bundle contient le snapshot compilé de 27 fichiers de la bibliothèque avec masque. Le snapshot de 26 dépendances et la bibliothèque ABBA antérieure restent immuables. La désactivation de la macro du masque sur les nouvelles sources produit exactement le SHA de l’ancienne bibliothèque ; les seules différences de sources compilées concernent le masque et ses points d’appel.

Les tests natifs du graphe et les quatre tests du masque sur petits index contrôlent insert/update/batch, réouverture, suppressions, fallback et égalité des résultats ; les preuves 113M viennent des campagnes et du contrôle de même couche ci-dessus. Les prototypes restent opt-in, sans changement du chemin produit par défaut. Aucun résultat de test sur petit index n’est transformé en mesure 113M.

Les oracles exacts normalisés sur le corpus figé sont combinés avec les ajouts visibles au snapshot atomique de chaque requête. Journaux, métadonnées et vecteurs normalisés des ajouts sont audités ; les IDs et scores retournés sont vérifiés. Les temps d’oracle, d’ouverture, d’éviction et de vérification des SHA restent séparés.

Limite de provenance de l’ABBA 2 Go conservée : ses manifests de lancement omettaient le hash du fichier de cas. L’audit final l’authentifie avec le hash publié avant la campagne, ses identités inode/horodatages et une capture complémentaire pendant la première passe ; cette capture n’est pas présentée comme une preuve initiale de chaque lancement.

La [campagne initiale 113M](fission-live-113m-20261205.md) reste distincte. Le diagnostic 2 Go et les deux passes exploratoires 4 Go n’établissent ni une capacité à un milliard de vecteurs, ni la stabilité à long terme du débit et de la latence, ni une garantie multi-producteur.

Les fichiers sélectionnés et leurs SHA-256 sont dans [le manifeste](fission-live-4gb-113m-20261206/manifest.json). Aucune base, bibliothèque binaire, vecteur source ou secret n’est copié. Les références binaires d’oracle restent locales et sont identifiées par leur hash dans les audits.
