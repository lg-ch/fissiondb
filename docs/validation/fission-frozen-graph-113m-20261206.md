# Routage par graphe et ingestion Fission sur 113 millions — 6 décembre 2026

Le graphe atteint **169,69 vecteurs/s** avec recherche simultanée, ACK et attente finale des scissions inclus, contre **89,05 vecteurs/s** pour le routage exhaustif (90,55 %). Le p95 servi est **651,00 ms** ; le recall dense@10, moyenné à poids égal par requête observée, est **98,9062 %** (64/64 requêtes distinctes).

Le verdict des objectifs est **non atteint**. Un audit d’intégrité réussi ne signifie pas que les objectifs de débit, latence et recall sont atteints.

## Périmètre et méthode

Base figée de **113 520 750 vecteurs MS MARCO, 1 024 dimensions**, réutilisée en lecture seule. Quatre nouvelles couches live indépendantes reçoivent chacune **65 536 nouveaux IDs**, utilisant les mêmes vecteurs existants du préfixe [0, 65 536), et les mêmes métadonnées. Ordre **exhaustif / graphe / graphe / exhaustif** ; 262 144 insertions mesurées au total. Cela ne réingère pas les 113 millions de vecteurs et ne qualifie pas un milliard.

Un producteur sans temporisation, commits de 256 lignes, un lecteur continu et le worker de scission partagent les CPU 5/6 et un cgroup plafonné à **2 000 000 000 octets**, sans swap. Recherche à **12 288 probes / rerank 400**, vecteurs en O_DIRECT, filtres catégorie et date synthétiques inchangés. Ce réglage de recherche provient de la campagne précédente ; aucun réglage sur la validation courante. Le cache reste retenu pendant chaque passe après les demandes d’éviction préalables ; 16 requêtes de calibration servent d’échauffement hors mesure.

La calibration précédente sur 16 requêtes avait plafonné à **96,875 %** de recall : aucun réglage de sa grille n’atteignait simultanément 98 % et un p95 inférieur à 400 ms. Le réglage 12 288/400 est donc le choix de repli prévu avant validation, pas une calibration réussie à ces seuils. Le recall du panel de validation ci-dessus reste une mesure distincte.

Le profil **degré 32 / build_ef 192 / ef 128** est choisi avant validation : accord ordonné des deux ancres **99,8047 %** sur 1024 vecteurs indépendants des insertions, seuil prévu de 99,5 %. Le graphe conserve les octets A8 et le score entier du chemin exhaustif (échelles constantes à 1, égalités départagées par ID). Cet accord de routage n’est pas le recall documentaire. La préparation initiale prend **188,57 s** et le graphe possède **37 141 632 octets**, hors ancres empruntées. Les temps du diagnostic de qualification contiennent graphe **et** référence exhaustive ; ils ne sont pas un débit d’ingestion.

Protocole : [protocol.json](fission-frozen-graph-113m-20261206/protocol.json). Profil gelé : [routing-choice.json](fission-frozen-graph-113m-20261206/routing-choice.json). Qualification : [routing-preflight.json](fission-frozen-graph-113m-20261206/routing-preflight.json). Audit indépendant : [independent-comparison-audit.json](fission-frozen-graph-113m-20261206/independent-comparison-audit.json).

## Résultats simultanés

Les requêtes primaires commencent dans l’intervalle monotone réel **[début producteur, dernier ACK)**. Les indicateurs hérités « writer actif » ne définissent pas ce groupe. Le recall pondéré par appel et celui à poids égal par ID de requête sont distincts : une passe plus lente répète davantage le panel.

| Mode, deux passes | Débit ACK | Débit ACK + scissions | Débit avec construction amortie | Recall macro | Recall par appel | Appels / IDs distincts | Médiane / p95 servis |
|---|---:|---:|---:|---:|---:|---:|---:|
| Exhaustif | 89,05 v/s | 89,05 v/s | 89,05 v/s | 98,9062 % | 98,9184 % | 2635 / 64 | 555,11 / 649,23 ms |
| Graphe | 170,06 v/s | 169,69 v/s | 113,61 v/s | 98,9062 % | 98,9203 % | 1380 / 64 | 554,50 / 651,00 ms |

Les débits regroupés sont le nombre total de vecteurs divisé par la somme des durées ; ils ne sont pas une moyenne arithmétique des débits. « Avec construction amortie » ajoute la construction du graphe de chaque passe au temps ACK + scissions ; ouverture, échauffement et oracles restent séparés. Le délai ACK inclut les travaux du producteur et l’écriture de sa trace. Le p95 est le rang supérieur ceil(0,95 × N), sans interpolation.

| Passe | ACK + scissions | Débit | Construction graphe | Ouverture | Requêtes simultanées / IDs | Recall macro | p95 servi |
|---|---:|---:|---:|---:|---:|---:|---:|
| run1-baseline | 733,35 s | 89,37 v/s | 0,00 s | 1,15 s | 1323 / 64 | 98,9062 % | 644,93 ms |
| run2-graph | 381,70 s | 171,69 v/s | 190,66 s | 1,13 s | 683 / 64 | 98,9062 % | 652,07 ms |
| run3-graph | 390,72 s | 167,73 v/s | 190,64 s | 1,18 s | 697 / 64 | 98,9062 % | 650,77 ms |
| run4-baseline | 738,53 s | 88,74 v/s | 0,00 s | 1,15 s | 1312 / 64 | 98,9062 % | 656,25 ms |

Les résultats après le dernier ACK sont exclus des latences simultanées ci-dessus. Ils peuvent recouvrir l’attente finale des scissions :

| Mode | Appels après ACK | Médiane / p95 après ACK |
|---|---:|---:|
| Exhaustif | 51 | 572,54 / 647,27 ms |
| Graphe | 26 | 585,22 / 656,62 ms |

## Coûts natifs et mémoire

| Passe | Normalisation | Routage figé | Append natif | Part routage / temps ACK | Part append / temps ACK |
|---|---:|---:|---:|---:|---:|
| run1-baseline | 0,17 s | 488,17 s | 241,59 s | 66,5667 % | 32,9435 % |
| run2-graph | 0,16 s | 23,43 s | 354,71 s | 6,1391 % | 92,9276 % |
| run3-graph | 0,16 s | 23,25 s | 362,18 s | 5,9774 % | 93,0980 % |
| run4-baseline | 0,17 s | 495,19 s | 239,73 s | 67,0517 % | 32,4607 % |

Le temps append regroupe encodage, attentes des verrous, écritures, fsync et publication. Il n’isole pas à lui seul l’attente des lecteurs. Les scissions en arrière-plan ne sont pas un coût à additionner à ces durées. Le code conserve actuellement un verrou de lecture pendant filtres, I/O et reranking ; l’append prend un verrou exclusif pour réservation puis publication. Une prochaine optimisation peut utiliser une génération stable par requête avec récupération différée, après mesure séparée des attentes. Supprimer simplement ce verrou compromettrait la cohérence des suppressions et modifications.

| Mode | Pic RSS ingestion | Pic cgroup ingestion, cache compris |
|---|---:|---:|
| Exhaustif | 403 841 024 octets | 1 999 998 976 octets |
| Graphe | 433 164 288 octets | 1 999 998 976 octets |

Les observations kernel en cours de processus incluent le cache de fichiers et toute la phase d’ouverture/préparation. Aucun OOM ni swap n’est observé dans les preuves auditées. Le pic RSS seul ne représente pas la RAM totale. Les éventuels compteurs systemd terminaux après disparition du cgroup ne remplacent pas ces observations.

| Objectif simultané | Graphe |
|---|---|
| Débit > 1 000 vecteurs/s, scissions comprises | non atteint |
| p95 servi < 400 ms | non atteint |
| 64 requêtes distinctes couvertes | atteint |
| Recall dense@10 macro ≥ 98 % | atteint |
| Pic cgroup ≤ 2 Go, cache compris | atteint |
| Aucun OOM ni swap | atteint |

## Modifications, suppressions et reprise

La troisième passe, avec graphe, est prolongée par **94 opérations** et **106 requêtes recouvrant un appel d’écriture**. Les vecteurs, catégories et dates, les reçus idempotents, les suppressions répétées et les états de snapshot sont contrôlés. Le processus reçoit SIGKILL après ACK et après création d’une queue post-checkpoint ; ce signal volontaire est conservé comme tel dans les preuves, sans être présenté comme un OOM.

Après réouverture, 64 requêtes de panel sont auditées. Les contrôles ANN indépendants sans allowed_ids retrouvent **16/16 survivants** et constatent **8/8 suppressions absentes**. Ces 24 cibles comprennent base figée, ajouts de la passe et ajouts CRUD. IDs et scores renvoyés sont vérifiés ; ces self-queries diagnostiques ne remplacent ni le recall du panel ni le test de latence 400 ms.

| Phase distincte du panel ABBA | Requêtes | Recall dense@10 par appel | Médiane / p95 |
|---|---:|---:|---:|
| CRUD, ensemble de la phase | 108 | 99,0741 % | 584,19 / 680,30 ms |
| Reprise après SIGKILL | 64 | 98,9062 % | 576,97 / 671,41 ms |
| Self-queries ANN des cibles | 24 | sans mesure de recall du panel | 663,28 / 731,23 ms |

Preuves : [CRUD avant SIGKILL](fission-frozen-graph-113m-20261206/runs/run3-graph/mutations/ready.json), [reprise](fission-frozen-graph-113m-20261206/runs/run3-graph/mutations/recovery/report.json), [ANN après reprise](fission-frozen-graph-113m-20261206/runs/run3-graph/ann-crud/report.json).

## Diagnostic séparé sans lecteur

Une nouvelle couche indépendante reçoit 65,536 insertions avec le même graphe, **sans recherche simultanée**. Débit ACK + scissions : **2 215,92 v/s** ; avec construction amortie : **299,05 v/s**. Routage natif : 22,55 s ; append natif : 3,60 s. Cette passe n’a ni lecteur, ni échauffement de requêtes ; elle ne qualifie pas le débit simultané, le recall ou le p95. L’écart est un diagnostic de contention et de charge, sans attribution exclusive aux verrous en l’absence de chronométrage individuel des attentes.

[Rapport sans lecteur](fission-frozen-graph-113m-20261206/isolated-write/ingestion/report.json) ; [audit du journal](fission-frozen-graph-113m-20261206/isolated-write/ingestion/journal-audit.json).

## Provenance et limites

Bibliothèque mesurée : `eb817fbe46c7ee8eb5464ae994d86ccfe357b2f700ff32445a90e339b200978a`. 4 tests natifs distincts passent ; une première tentative sandbox refusait la création de contextes io_uring et reste conservée séparément. Compilation normale sans macro inchangée en comportement ; prototype non activé par défaut.

Les mêmes vecteurs normalisés, métadonnées, reçus et filtres sont prouvés pour les quatre couches ; les chaînes de routage sont vérifiées dans chaque journal. Les oracles combinent la référence exacte normalisée sur 113 millions et les ajouts visibles au snapshot atomique de chaque requête. Les chronométrages des oracles, contrôles de hash et évictions ne sont pas des latences servies.

Limite de provenance conservée : les manifests de lancement omettaient le hash du fichier de cas. L’authentification s’appuie sur son hash déjà publié avant cette campagne, l’identité inode/horodatages inchangée et une capture complémentaire pendant la première passe ; cette capture n’est pas antidatée comme un hash initial par lancement.

La [campagne précédente](fission-live-113m-20261205.md) mesurait environ 90,8 vecteurs/s sur 131 072 ajouts. La comparaison causale ici est l’ABBA courant, sur 65 536 ajouts par passe, avec instrumentation identique des deux modes. Les anciens résultats sont conservés sans réécriture.

Les preuves sélectionnées sont listées dans [le manifeste SHA-256](fission-frozen-graph-113m-20261206/manifest.json). Aucune base, bibliothèque binaire, clé ou donnée d’accès n’est publiée. Les références binaires d’oracle restent locales et sont identifiées par leur hash dans les audits.
