# Publication différée Fission sur 113 millions — 6 décembre 2026

L’essai prolongé a publié **1 200 128 ajouts à 940,971 vecteurs/s**, dernière publication comprise, avec un flux proposé à 1 000/s. Le recall dense@10 à poids égal par requête est **98,90625 %**. La visibilité respecte les 15 minutes demandées : retard maximal exact **375,317 s**. En revanche, le **p95 servi de 457,719 ms manque l’objectif strict inférieur à 400 ms**. L’audit d’intégrité passe ; tous les objectifs de performance ne sont donc pas atteints.

Le writer, le lecteur, son chargeur, les contextes transitoires et le cache partagent une limite de **4 Go au total**, sans swap. La capture après fermeture du writer et sortie du lecteur confirme zéro OOM. Ces résultats portent sur un prototype local et un essai d’environ vingt minutes d’arrivées, sans qualification 1B ou production continue.

## Périmètre et protocole

La base figée de **113 520 750 vecteurs, dimension 1 024**, ses métadonnées catégorie/date synthétiques et ses références exactes sont réutilisées. Chaque ajout reçoit un nouvel ID et reprend un vecteur existant : les 113 millions ne sont pas réingérés. Le writer permanent utilise Fission et le graphe de routage ; le second processus sert une génération préparée. Deux banques privées alternent. Le lecteur charge la suivante pendant les recherches sur l’ancienne, vérifie les mutations puis bascule entre deux requêtes. Il ferme l’ancien contexte avant que sa banque puisse être réutilisée.

Les recherches gardent **12 288 probes / rerank 400**, un thread, O_DIRECT vectoriel et le masque exact des filtres. La construction du masque reste dans la latence servie. Routage : degré 32, build_ef 192, ef 128. Ces réglages étaient fixés avant validation. La calibration héritée avait plafonné à **96,875 % sur 16 requêtes**, sans satisfaire conjointement ses objectifs ; 12 288/400 est son choix de repli prévu, pas une calibration réussie. Voir la [campagne précédente](fission-live-4gb-113m-20261206.md).

Le pilote v1 reçoit 4 × 65 536 ajouts. L’essai prolongé v2 reçoit **4 × 300 032** ajouts. V2 ajoute un checkpoint du writer après drainage et avant export, pour réutiliser les blocs retirés de l’arène. Il ne compacte pas le journal ni ne réduit la taille maximale déjà atteinte. Les deux essais restent séparés.

L’arrivée de la ligne i est fixée à `t0 + (i+1)/1000` ; les lots natifs contiennent 256 lignes. Les pauses ne décalent jamais t0. L’entrée est toutefois une file virtuelle adossée aux sources immuables, sans service externe d’acceptation durable. L’ACK natif signifie « indexé et durable » ; la visibilité est une étape ultérieure.

À chaque cycle, les tests modifient métadonnées et vecteur, suppriment puis répètent la suppression, sur des IDs figés et live. Par essai : **32 appels de mutation**, 4 retries idempotents conservant l’ID sans résurrection et 4 modifications d’IDs supprimés refusées. Chaque génération couvre les **64 requêtes de validation** ; les 16 requêtes initiales d’échauffement sont distinctes.

## Résultats audités

La fenêtre primaire va de t0 à la première réponse utilisant la dernière génération. Les appels suivants, nécessaires pour terminer son panel, restent conservés séparément. Sources : [audit pilote](fission-delayed-publication-113m-20261206/runs/pilot-a1/independent-trial-audit-a1.json) et [audit prolongé](fission-delayed-publication-113m-20261206/runs/steady-a1/independent-trial-audit-a1.json).

| Mesure | Pilote v1 | Prolongé v2 |
|---|---:|---:|
| Ajouts proposés, acquittés et publiés | 262 144 | 1 200 128 |
| Durée jusqu’à première réponse finale | 277,424 s | 1 275,414 s |
| Débit, dernière publication comprise | 944,921 v/s | 940,971 v/s |
| Appels dans la fenêtre / appels conservés | 825 / 889 | 3 439 / 3 503 |
| Latence servie médiane / p95 / max | 323,317 / 408,588 / 582,656 ms | 369,819 / 457,719 / 595,857 ms |
| Recall dense@10, poids égal par requête | 98,90625 % | 98,90625 % |
| Recall dense@10, pondéré par appel dans la fenêtre | 98,90909 % | 98,91247 % |

Le débit vaut `ajouts / durée jusqu’à première réponse finale`. Un flux temporisé à 1 000/s ne mesure pas une capacité maximale supérieure à 1 000/s. Les quatre fins de cycle v2 acquittent leur dernier lot avec **0,082 à 0,158 s** de retard, sous le seuil fixé de 2 s ; le backlog final est nul. Cela prouve le rattrapage sur ces quatre cycles, pas sa stabilité pendant plusieurs jours.

Les enveloppes extérieures des appels v2 donnent médiane/p95/max **369,893 / 457,784 / 595,922 ms**. Sur les 3 502 intervalles entre réponses de toute la passe : **371,629 / 458,979 / 1 048,953 ms**. Ces intervalles rendent visibles les interruptions entre appels ; leur maximum dépasse une seconde.

Les **296,47 v/s** de l’ancienne passe avec recherches et écritures sur la même vue mutable restent un point de comparaison historique. Volume, durée, organisation des lecteurs et borne finale diffèrent : ce rapprochement n’est pas une comparaison contrôlée du gain.

## Fraîcheur et mémoire

La fraîcheur est calculée pour chaque ajout à partir de sa première réponse dans la génération publiée. Le seuil de **900 s** porte sur l’arrivée → visibilité, indépendamment de la latence des recherches.

| Délai, médiane / p95 / maximum en secondes | Pilote | Prolongé |
|---|---:|---:|
| Arrivée → première réponse visible | 42,409 / 72,612 / 80,815 | 200,197 / 339,942 / 375,317 |
| ACK d’ajout → première réponse visible | 42,166 / 71,952 / 79,107 | 199,923 / 339,090 / 365,956 |
| ACK de mutation → première réponse visible | 9,303 / 15,124 / 15,158 | 52,032 / 75,059 / 75,095 |

Les deux premières lignes portent respectivement sur 262 144 et 1 200 128 ajouts ; la dernière sur 32 appels de mutation par essai. Les distributions d’ACK natifs portent sur des **lots**, et non des vecteurs individuels : en v2, médiane/p95/max **126,525 / 157,046 / 759,230 ms**.

Le cgroup commun, limité aux CPU 5 et 6 de la GB10, atteint **3 999 997 952 octets**, cache et préparation compris, pour une demande de 4 000 000 000 octets arrondie par le noyau. Les pics RSS relevés en fin d’essai sont **674 627 584 octets pour le writer** et **1 165 369 344 pour le lecteur** ; on ne les additionne pas comme une mesure de pic simultané. La [capture après fermeture](fission-delayed-publication-113m-20261206/runs/steady-a1/terminal-memory.json) confirme `oom=oom_kill=oom_group_kill=0`, swap nul et aucun enfant actif. La limite mémoire a été sollicitée ; absence d’OOM ne signifie pas absence de reclaim.

Pour le pilote, systemd conserve le pic intégral mais a supprimé le cgroup après sortie : les compteurs terminaux OOM/swap ne sont pas disponibles. Les captures pendant son exécution montrent zéro OOM/swap. Les observations de cgroup indisponibles ou invalides sont préservées et exclues de l’audit. La capture v2 ci-dessus est faite avant la sortie du processus, après fermeture ; elle n’est pas une lecture du cgroup après sa suppression.

## Coûts de publication et de chargement

En v2, toutes les étapes non initiales restent dans l’horloge d’arrivée et le délai jusqu’à visibilité. Le rejeu logique est une partie de l’ouverture : **ces colonnes ne s’additionnent pas**. La fermeture désigne l’ancien contexte lors de la bascule. [Détail brut et analyse](fission-delayed-publication-113m-20261206/runs/steady-a1/read-latency-analysis.json).

| Génération | Ajouts cumulés | Checkpoint writer, s | Export, s | Dont verrou writer, s | Ouverture lecteur, s | Dont rejeu logique, s | Fermeture ancienne vue, s |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | 0 | 0,002 | 0,004 | 0,004 | 0,598 | 0,000 | — |
| 2 | 300 032 | 0,019 | 3,782 | 3,782 | 16,109 | 11,764 | 0,042 |
| 3 | 600 064 | 0,013 | 6,621 | 6,620 | 33,206 | 24,485 | 0,296 |
| 4 | 900 096 | 0,012 | 8,658 | 6,267 | 52,369 | 40,449 | 0,487 |
| 5 | 1 200 128 | 0,014 | 11,212 | 6,749 | 62,435 | 51,764 | 0,618 |

La génération 1 est préparatoire. La construction initiale du graphe v2 prend **192,940 s**, hors intervalle d’arrivée ; ouverture initiale, copie privée des métadonnées, échauffement et audits hors ligne sont également séparés. Les quatre checkpoints pendant l’arrivée totalisent **0,057 s**. Chaque lecteur charge exactement le checkpoint Fission : zéro reconstruction et zéro rejeu Fission. En revanche, G5 rejoue **1 200 152 enregistrements logiques** et recrée un `live.rows` de **4 915 724 288 octets**.

Dans la fenêtre v2, les **402 recherches chevauchant un chargement** ont médiane/p95 **401,791 / 521,239 ms** ; les **3 037 autres**, **364,153 / 447,766 ms**. Les deux groupes couvrent 64 requêtes distinctes mais avec des fréquences, générations et états de cache différents. C’est une association descriptive, sans causalité démontrée. Le groupe sans chevauchement manque aussi l’objectif de 400 ms.

Les compteurs I/O sont ceux du thread chargeur autour de l’ouverture : `rchar/wchar` comptent les octets d’appels système, `read_bytes/write_bytes` sont des imputations Linux. Ils ne représentent ni des octets uniques par fichier ni le trafic total du disque, et ne doivent pas être additionnés. La taille de `live.rows` n’est pas une mesure d’écriture physique.

## Exactitude et preuves

L’[oracle indépendant](fission-delayed-publication-113m-20261206/runs/steady-a1/oracle-a1/report.json) passe sur les **3 503 appels** et les cinq générations ; le pilote en couvre 889. Il parcourt tous les enregistrements, vérifie checksums, chaînes de routage, métadonnées, reçus, bornes d’ACK et préfixes publiés. Les **1 200 136 vecteurs ajoutés ou remplacés** de v2 sont identiques bit à bit à la normalisation indépendante calculée en float64 puis arrondie en float32. L’oracle score chaque ajout et les versions modifiées éligibles indépendamment. Les IDs figés modifiés sont retirés de la référence puis réinsérés dans leur état propre à la génération ; le top100 figé conserve assez de candidats inchangés pour reconstruire le top10 exact.

IDs, scores, versions vectorielles, catégories, dates, cardinalités et exclusion des IDs supprimés sont contrôlés. L’erreur maximale de score retourné vaut **2,73 × 10⁻⁷** ; aucune frontière numérique ambiguë n’est détectée. Le recall macro donne le même poids aux 64 requêtes, séparément du recall pondéré par répétition.

Preuves sur petits index, distinctes des performances 113M : **5 tests natifs** passent (égalité IDs/scores, CRUD, corruption, alias, six points d’échec et SIGKILL pendant export) ; **2 tests v2** passent (réutilisation de 19 blocs retirés et récupération de 256 enregistrements acquittés après checkpoint/SIGKILL, sans reconstruction complète). S’ajoutent 7 tests du protocole incluant SIGKILL autour de CURRENT, 10 contrôles des helpers, 9 tests de l’oracle et 28 contrôles de l’auditeur. Voir [preuves natives](fission-delayed-publication-113m-20261206/native-tests/native-tests-summary.json), [checkpoint](fission-delayed-publication-113m-20261206/sources/work/fission-delayed-publication-113m-20261206/checkpoint-v2-tests/verification.json) et [revue v2](fission-delayed-publication-113m-20261206/sources/work/fission-delayed-publication-113m-20261206/prelaunch-v2-independent-review.json).

## Limites et suite technique

Le journal logique est encore rejoué entièrement à chaque ouverture ; les reçus idempotents restent en mémoire. L’export vérifie les préfixes, compare toute l’arène et conserve un verrou writer pendant sa copie. Dans cette passe, tous les octets de codes ont été réécrits à chaque export non initial. Writer et banques conservent leurs journaux, vecteurs dérivés et codes : il faut encore borner l’état logique, les reçus, le coût d’ouverture et la croissance disque.

Le runner ne reprend pas automatiquement depuis CURRENT après arrêt. Il manque la réconciliation offre/ACK/banques, une file d’entrée durable, la reprise du service et sa qualification sous panne. Les banques partagent le même hôte/filesystem et autorisent un propriétaire lecteur à la fois ; ce n’est pas une réplication réseau. Le graphe writer est reconstruit au démarrage. La [revue de production](fission-delayed-publication-113m-20261206/sources/work/fission-delayed-publication-113m-20261206/production-limitations-review.json) détaille ces étapes. Aucun résultat à un milliard de vecteurs n’est déduit de cette campagne.

HEAD reste `e807a4485a951f96b70bc35feb24b853b11c73de`. Bibliothèque mesurée : `32416876923f2fe68307afaff3c892a265312e037c9efecc572cd182ec7728ab`. Le prototype est opt-in ; macro désactivée, le binaire retrouve exactement le SHA antérieur. Les preuves publiées excluent bases, vecteurs et secrets : [manifest des 234 fichiers](fission-delayed-publication-113m-20261206/manifest.json), SHA **`ef08be676dfe137796f7ac9ebe35650d31745ce707bf6c0f06d51f61da17dbe8`**.
