# Scaleway : publication différée sur 113 millions de vecteurs

État récupéré et vérifié le 10 décembre 2026 : référence lecture seule, pilote
scalaire et essais longs AVX2 à deux et quatre cœurs terminés et audités. À
quatre cœurs, l’ingestion suit les arrivées à 1 000/s pendant les 20 minutes
testées, mais la latence p95 de recherche reste à 728,605 ms. Le premier lecteur
filtré régresse sur les deux architectures et reste désactivé. Aucun essai n’a
été relancé pendant cette reprise.

## Mesures certifiées

Corpus MS MARCO de 113 520 750 vecteurs, dimension 1024, catégorie et date
synthétiques exactes. Configuration gelée : 12 288 cellules, rerank 400. La même
vérité exhaustive locale et les mêmes 64 requêtes de validation sont réutilisées.
BM25 n’est pas exécuté.

| Mesure | Lecture seule | Pilote scalaire concurrent | Essai long AVX2 concurrent |
|---|---:|---:|---:|
| Requêtes pendant arrivées/vidange | 64, lecture seule | 657 | 2 160 |
| Requêtes auditées au total | 64 | 721 | 2 224 |
| Recall@10, moyenne égale par requête | 98,90625 % | 98,90625 % | 98,90625 % |
| Latence médiane | 500,830 ms | 513,272 ms | 604,010 ms |
| Latence p95 | 554,279 ms | 629,408 ms | 901,852 ms |
| Pic RSS d’un processus | 359 456 768 octets | 813 158 400 octets | 1 166 864 384 octets |
| Pic cgroup capturé, cache attribué inclus | 3 302 539 264 octets¹ | 3 999 997 952 octets | 3 999 997 952 octets |
| OOM / swap observés | 0 / 0 | 0 / 0 | 0 / 0 |

¹ La capture de référence couvre la fermeture du worker. Son wrapper a ensuite
échoué en lisant un `io.stat` optionnel indisponible : les 64 mesures et la capture
après fermeture existent, mais aucun pic terminal supplémentaire n’est inventé.
La référence n’a pas été rejouée. Les wrappers suivants acceptent ce champ absent.

Le pilote présente 262 144 vecteurs à 1 000/s pendant 262,144 s, avec quatre
publications de 65 536 insertions et 32 opérations de modification/suppression.
Tous sont visibles après 352,158 s, soit **744,392 vecteurs/s vidange comprise**.
Le retard d’ACK augmente de 14,984 s à 68,175 s entre les quatre fins de cycle :
cet essai ne démontre pas un débit soutenu de 1 000/s. La fraîcheur depuis
l’arrivée atteint 155,549 s au maximum et 142,442 s au p95, sous la borne de
900 s. Les mutations deviennent visibles en 21,927 s maximum après ACK.

La cible p95 de 400 ms n’est pas atteinte ici. L’ouverture initiale de 1,189 s et
la construction du graphe scalaire de 812,862 s précèdent l’horloge d’arrivée et
les latences servies. Pendant l’ingestion, le routage cumule 241,044 s : le nouveau
kernel AVX2 vise ce poste. Les événements d’ouverture des générations et les
intervalles entre réponses restent conservés dans les lignes brutes ; le plus
grand intervalle entre réponses atteint 1 172,802 ms.

L’essai long AVX2 présente **1 200 128 insertions à 1 000/s pendant
1 200,128 s**, avec quatre publications et 32 mutations. Toutes sont visibles
après 1 352,117 s : **887,592 vecteurs/s, vidange comprise**. Les deux premiers
cycles finissent avec moins de 0,226 s de retard d’ACK ; les suivants atteignent
12,771 puis 57,943 s. Le débit soutenu de 1 000/s n’est donc pas démontré. La
fraîcheur depuis l’arrivée reste sous 900 s : p95 400,420 s et maximum 452,020 s.
Les mutations deviennent visibles en 95,972 s maximum après ACK.

Les 2 224 réponses sont vérifiées par l’oracle exact sur chacune des cinq
générations, avec tous les IDs/scores/filtres et le journal complet. Aucun cas
numérique ambigu ; écart maximal de score 2,72937e-7. La préparation du graphe
AVX2 prend 366,004 s et l’ouverture initiale 1,223 s, avant l’horloge d’arrivée.
Le plus grand intervalle entre réponses est 2 397,393 ms. Le pilote scalaire et
l’essai long ont des durées et tailles de publication différentes : leur rapport
de débit ne constitue pas une mesure isolée du gain SIMD.

## Portage et ressources

Hôte existant : AMD EPYC 7232P, 8 cœurs / 16 threads, 64 Go, un domaine NUMA,
deux NVMe Samsung en RAID1 sain. Aucun RAID, serveur loué ni corpus n’a été ajouté.
Les processus lecteur et rédacteur partagent un cgroup de 4 000 000 000 octets
(effectif 3 999 997 952), sans swap, quota de deux CPU. `taskset` et les états
réels valident l’affinité 5–6, `cpu.max=200000 100000` et le cpuset effectif 5–6.
Le chargement des générations et le cache entrent dans ce même budget.

Ces trois essais demandent une éviction ciblée `POSIX_FADV_DONTNEED` des fichiers
sources avant ouverture. Ils ne mesurent pas la résidence initiale avec
`mincore` : le pic observé inclut le cache attribué au cgroup, mais la disparition
effective de tout cache préchargé ailleurs n’a pas été vérifiée. Le nouvel essai
du lecteur filtré ajoute cette vérification sur Scaleway, où les fichiers
appartiennent au compte du worker. Aucun cache global n’est vidé.

Les vecteurs FP16 et le Cascade existants ont été réutilisés. Les ancres ont été
reconstruites par le tirage seed 52 du contrat d’origine ; les résidus natifs ont
été reconstitués sans perte à partir des préfixes/suffixes Cascade avec checksums.
SHA des ancres, résidus et métadonnées identiques à GB10. Seulement environ 4 Mo
de sources, contrats et petites vérités ont traversé le réseau. Le lecteur natif
est ouvert en mode residual-only, sans fabriquer de `blocks.bin` inutile.

La référence produit les mêmes 64 listes ordonnées top10 que GB10 ; l’écart
maximal de score est de 1,78814e-7. L’oracle indépendant du pilote vérifie les
721 réponses, tous les filtres et préfixes de générations, les insertions,
remplacements de vecteur/métadonnées, suppressions répétées, idempotence et rejet
d’une mise à jour d’un ID supprimé. Aucune frontière numérique ambiguë ; écart
maximal de score retourné 2,22616e-7.

## Incidents préservés et changements contrôlés

L’audit initial du pilote échouait uniquement parce qu’il exigeait neuf fichiers
sources, dont `blocks.bin`, absent du mode residual-only déclaré avant mesure.
L’audit v2 vérifie les huit chemins exacts, leur identité avant/après et l’absence
de `blocks.bin`. Le premier audit reste conservé. Aucune mesure, vérité ou preuve
source n’a été réécrite ; l’oracle n’a pas été recalculé.

Le routeur d’ingestion avait un kernel NEON mais une boucle C générique sur x86.
La version SIMD réutilise les produits scalaires entiers exacts AVX2/AVX512 du
moteur. 8 352 comparaisons vérifient arithmétique, queues, guard pages, topologie
complète, réparations, IDs/scores de routage et nombre de produits scalaires.
Le contrôle passe sur ARM et sur Scaleway avec backend AVX2. Le test long utilise
un clone de la bibliothèque de référence ne changeant que ce routeur.

Le sidecar expérimental d’IDs, désactivé par défaut, passe huit tests de parité,
CRUD, corruption et budget mémoire sur ARM et x86. Ses 909 487 432 octets et
221 609 pages sont reconstruits et vérifiés sur chaque hôte à partir des résidus
existants. Il n’est pas activé dans le test long d’ingestion SIMD. La comparaison
ABBA lecture seule utilise le même binaire avec le sidecar ouvert dans les deux
modes ; elle mesure l’effet de sélectionner les pages de codes, pas le coût total
du sidecar face à un produit qui n’en possède pas.

Ce montage utilise deux processus sur le même hôte. Il ne valide ni une réplica
réseau, ni la haute disponibilité, ni une file d’entrée durable externe, ni un
fonctionnement permanent, ni un index d’un milliard de vecteurs. Le stockage de
cet hôte ne contient pas un corpus FP16 1B1024, qui exigerait 2,048 To pour les
seuls vecteurs bruts.

## Essai à quatre cœurs : terminé et audité

Le binaire SIMD sans sidecar, les 1 200 128 arrivées, les publications, les
filtres et le budget de 4 Go restent identiques. L’affinité passe des deux cœurs
5–6 aux quatre cœurs physiques distincts 3–6, et le quota de 200 % à 400 %.
Le protocole est gelé avant le lancement du 6 décembre à 20:30:25 UTC. L’audit
exact s’achève le même soir ; la reprise du 10 décembre retrouve les unités
terminées avec leurs invocations initiales, sans redémarrage ni nouvelle mesure.

| Mesure, ingestion et recherche concurrentes | Deux cœurs | Quatre cœurs |
|---|---:|---:|
| Arrivées offertes | 1 000/s pendant 1 200,128 s | identiques |
| Retard ACK maximal en fin de cycle | 57,943 s | **0,439 s** |
| Débit avec publication finale comprise | 887,592 vecteurs/s | **925,714 vecteurs/s** |
| Temps jusqu’à visibilité finale | 1 352,117 s | 1 296,435 s |
| Latence médiane servie | 604,010 ms | 561,101 ms |
| Latence p95 servie | 901,852 ms | **728,605 ms** |
| Fraîcheur p95 depuis l’arrivée | 400,420 s | 355,974 s |
| Fraîcheur maximale depuis l’arrivée | 452,020 s | **396,338 s** |
| Visibilité maximale des mutations après ACK | 95,972 s | 95,802 s |
| Recall@10, moyenne égale par requête | 98,90625 % | 98,90625 % |
| Pic RSS d’un processus | 1 166 864 384 octets | 1 152 745 472 octets |
| Pic cgroup observé, cache attribué inclus | 3 999 997 952 octets | 3 999 997 952 octets |
| OOM / swap | 0 / 0 | 0 / 0 |

Les quatre cycles se terminent avec respectivement 0,220, 0,179, 0,374 et
0,439 s de retard d’ACK. Les 1 200 128 insertions et 32 mutations sont visibles
à la fin ; le backlog final est nul. Cela valide le suivi de 1 000 arrivées/s
sur cet essai fini, sans démontrer un débit supérieur ni une stabilité continue.
La fraîcheur reste sous 15 minutes ; la cible de recherche à 400 ms est manquée.

L’oracle exact vérifie les **2 312 réponses**, dont 2 248 pendant l’intervalle
arrivées–visibilité finale. Les IDs et scores sont identiques à ceux de l’essai
deux cœurs pour chaque génération/requête correspondante. Le journal complet
et les cinq oracles de génération ont les mêmes SHA. L’audit couvre huit
remplacements de vecteur, huit remplacements de métadonnées, huit suppressions
et huit suppressions répétées, ainsi que l’idempotence et les filtres exacts.
Les sources figées sont inchangées. Les 55 observations de processus confirment
l’affinité 3–6 ; le quota effectif est `400000 100000`.

L’ouverture initiale de 1,250 s et la préparation du graphe de 361,188 s sont
hors horloge d’arrivée. L’intervalle maximal entre réponses est de 2 471,677 ms,
conservé séparément des latences servies. Chaque allocation CPU n’a fait l’objet
que d’un essai long : ces chiffres ne constituent pas une courbe de montée en
charge. La limite de vérification du cache initial décrite plus haut s’applique
aux deux essais longs. Le rapport worker d’origine indique encore « audit en
attente » ; il reste intact et les rapports d’audit définitifs séparés concluent
`pass`.

Preuves sélectionnées : [manifest du pilote](scaleway-delayed-publication-113m-20261206/manifest-pilot-a1.json),
[manifest de l’essai long SIMD](scaleway-delayed-publication-113m-20261206/manifest-steady-simd-a1.json),
[manifest de l’essai quatre cœurs](scaleway-delayed-publication-113m-20261206/manifest-steady-4cpu-a1-20261210.json),
[audit indépendant de reprise](scaleway-delayed-publication-113m-20261206/steady-4cpu-independent-recovery-audit-20261210.json).
Le [rapport du lecteur filtré](filtered-residual-io-113m-20261206.md) conserve les
mesures ABBA et explique pourquoi cette première variante n’est pas promue.
