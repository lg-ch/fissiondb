# DEEP1B — NVMe et correctif de filtrage, 10 décembre 2026

**Qualification ABBA terminée et audit réussi : 256 mesures sur 64 requêtes de validation distinctes.** Le correctif abaisse le p95 NVMe de **2 611,682 ms à 1 476,119 ms**, soit une réduction de **43,48 %**, avec exactement les mêmes IDs, bits des scores, nombres de candidats et cardinalités de filtres. Le recall@10 reste **98,59375 %**. La cible de recall de 98 % est atteinte ; **la cible de p95 à 400 ms est manquée**.

La mesure porte sur **1 000 000 000 vecteurs DEEP en 96 dimensions**, normalisés puis servis en FP16, sur la **DGX GB10**, avec les données, métadonnées, index et résiduels sur **NVMe**. Elle ne représente pas un milliard de vecteurs en 1024 dimensions. Le corpus 113M en 1024 dimensions et ses résultats restent distincts.

## Résultats mesurés

| Version NVMe | Mesures | Recall@10 | Médiane servie | p95 servi | QPS en boucle fermée |
|---|---:|---:|---:|---:|---:|
| Ancien code | 128 | 98,59375 % | 1 308,189 ms | 2 611,682 ms | 0,731 |
| Correctif a2 | 128 | 98,59375 % | 938,511 ms | 1 476,119 ms | 1,085 |

Le gain est de **1,394× sur la médiane** et **1,769× sur le p95**. La moyenne servie du correctif est de **920,502 ms**. Les QPS correspondent à un seul client séquentiel ; ils comprennent les diagnostics, contrôles de parité/filtres et écritures JSON avec fsync entre recherches. L’éviction, l’ouverture, les échauffements et l’audit des scores sont exclus de ce débit. Il ne s’agit pas d’un débit de saturation multi-client.

| Ordre réel | Médiane servie | p95 servi | Ouverture hors latence | Éviction préalable hors latence |
|---|---:|---:|---:|---:|
| A — ancien, passe 0 | 1 259,577 ms | 2 584,755 ms | 0,385 s | 1,451 s |
| B — correctif, passe 1 | 900,042 ms | 1 455,011 ms | 0,390 s | 1,892 s |
| B — correctif, passe 2 | 949,285 ms | 1 528,642 ms | 0,370 s | 1,864 s |
| A — ancien, passe 3 | 1 315,447 ms | 2 611,682 ms | 0,373 s | 1,869 s |

La [référence USB](deep1b-usb-baseline-20261210.md), récupérée après un échec terminal de liaison d’en-tête, reste publiée séparément : p95 de 6,034 s. Elle utilise les mêmes requêtes et paramètres, mais son régime de chauffe diffère. L’effet du correctif est établi ici par la comparaison ABBA sur le même NVMe.

## Contrat et mémoire

Les quatre passes utilisent chacune un cgroup neuf de **4 000 000 000 octets**, sans swap, un thread et **CPU 5**, avec quota d’un CPU. Le contexte de recherche est borné à 1 Go dans cette limite totale. Les réglages restent **2048 probes / 400 reranks / top 10**. Aucune nouvelle calibration ni adaptation à la validation n’a été effectuée. Chaque passe commence par 16 requêtes de chauffe fixes prises dans le panel de calibration, puis les mêmes 64 requêtes de validation avec cache retenu.

Les filtres combinent deux catégories synthétiques, des dates sur 7, 30, 90 ou 180 jours, et des dates absentes pour les IDs divisibles par 11. Les comparaisons de date utilisent des entiers en microsecondes. L’oracle exact du milliard complet, calculé sur les mêmes lignes FP16 normalisées, est réutilisé sans changement.

Le pic cgroup de chaque passe est de **3 999 997 952 octets**, plafond arrondi par le noyau, cache compris. Le pic RSS maximal est de **751 648 768 octets**. Ces pics couvrent les contrôles de fichiers, l’éviction, l’ouverture, les requêtes, l’audit des scores et la fermeture. **Aucun OOM ni swap** n’est observé. Les événements de pression au plafond mémoire sont conservés dans les preuves ; atteindre ce plafond n’est pas assimilé à un OOM.

Avant chaque ouverture, fsync et DONTNEED sont appliqués aux dix fichiers servis ; mincore confirme zéro page résidente pour chacun. Les quatre workers et le coordinateur ont tous terminé avec PID nul et code de sortie zéro. Les contrôles de lecteurs concurrents sont ponctuels et limités aux processus accessibles, avec les processus inaccessibles divulgués dans les preuves.

## Diagnostic d’une même requête au p95

La requête **9028 de la passe 2** correspond exactement au p95 regroupé du correctif. Le tableau décompose **cette seule recherche**, et ne somme pas des percentiles provenant de requêtes différentes.

| Phase de cette requête | Temps |
|---|---:|
| Construction du filtre catégorie/date | 1 094,915 ms |
| Lecture des résiduels vectoriels | 184,810 ms |
| Calcul des scores candidats | 170,321 ms |
| Export du masque du filtre | 9,084 ms |
| Routage | 3,160 ms |
| Reranking | 2,274 ms |
| Autres coûts non attribués par ces compteurs | 11,555 ms |
| **Latence servie complète** | **1 476,119 ms** |

Le filtre représente **74,18 %** du temps de cette recherche. Il lit **1 025 057 574 octets** de métadonnées en **28 lectures de listes d’identifiants**. Dans ses 1 094,915 ms, les unions prennent **502,088 ms**, les lectures **277,579 ms**, le décodage **108,282 ms**, les contrôles d’intégrité **48,075 ms** et les intersections entre groupes **8,845 ms** ; ces sous-compteurs ne couvrent pas toute la construction du filtre. La recherche admet 224 159 401 IDs au filtre et évalue 15 786 446 candidats. Elle retrouve les dix voisins de l’oracle.

Le correctif résout une grande partie du coût d’export du masque : sur les 128 lignes de chaque version, sa médiane passe de **356,894 ms à 8,850 ms** et son p95 de **1 141,504 ms à 20,812 ms**. La construction des ensembles de métadonnées reste coûteuse. Le profil détaillé de cette construction existe uniquement dans le nouveau binaire ; aucun profil ancien n’est inventé. Aucune extrapolation à 400 ms n’est présentée.

## Intégrité, préparation et limites

L’audit recalcule les recalls et agrégats, vérifie les 64 requêtes uniques répétées quatre fois, les 64 échauffements, les compteurs du masque, les bornes mémoire la fermeture des unités et l’absence de chevauchement des workers. Les IDs, bits des scores, nombres de candidats, octets vectoriels et cardinalités de filtres sont identiques entre les quatre passes et la référence USB. L’écart absolu maximal de l’audit indépendant des scores est **3,42946374854 × 10⁻⁷**.

La migration a calculé le SHA sur le flux source complet et vérifié la taille écrite avec fsync. Conformément à la demande de limiter les relectures, **aucune relecture intégrale indépendante de destination NVMe n’a été effectuée** : les champs de SHA de relecture restent nuls. Les identités des grands fichiers et les SHA des petits artefacts sont contrôlés, sans rehash intégral de la base, des résiduels ou des métadonnées. Cette méthode de migration est explicitement conservée dans le reçu.

Les quatre journaux de recherche sont privés ; les métadonnées de base sont partagées en lecture seule par liens durs créés avant le gel des identités, avec un cinquième lien réservé au CRUD. La tentative de préparation a2 a échoué avant mesure sur une comparaison d’horodatage du journal : le moteur réécrit les mêmes 64 octets à l’ouverture. Ses preuves et son script restent préservés. La préparation a3 réutilise les banques sans nouveau lien et vérifie strictement le contenu, le SHA et les valeurs de cet en-tête ; les fichiers de données et métadonnées conservent leurs contrôles d’identité stricts.

Ce résultat qualifie la recherche filtrée sur une base figée. L’ingestion live, le CRUD sur le milliard, la réplication, le débit multi-client et les déploiements distribués ne sont pas mesurés par cet ABBA. Le contrôle CRUD est exécuté séparément après la fermeture de cette campagne. La réutilisation du même panel permet une comparaison exacte des implémentations ; elle ne constitue pas un nouveau panel indépendant d’évaluation ANN.

## Preuves

- [Audit final](deep1b-nvme-filtering-20261210/campaign/audit.json), [sorties réelles des cinq unités](deep1b-nvme-filtering-20261210/campaign/terminal-units.json), [état final](deep1b-nvme-filtering-20261210/campaign/state.json).
- [Contrat gelé](deep1b-nvme-filtering-20261210/preparation/contract.json), [binding](deep1b-nvme-filtering-20261210/preparation/binding.json), [reçu de migration sans relecture](deep1b-nvme-filtering-20261210/storage/migration-receipt-a2.json).
- Lignes brutes : [ancien 0](deep1b-nvme-filtering-20261210/campaign/pass0-old/queries.jsonl), [correctif 1](deep1b-nvme-filtering-20261210/campaign/pass1-new/queries.jsonl), [correctif 2](deep1b-nvme-filtering-20261210/campaign/pass2-new/queries.jsonl), [ancien 3](deep1b-nvme-filtering-20261210/campaign/pass3-old/queries.jsonl).
- [Diagnostic de la requête au p95](deep1b-nvme-filtering-20261210/diagnostic-p95.json), [échec de préparation conservé](deep1b-nvme-filtering-20261210/preserved-failure-a2/failure.json), [amendement de journal](deep1b-nvme-filtering-20261210/launch/journal-stat-recovery-a3.json).
- [Manifest des 74 preuves sélectionnées](deep1b-nvme-filtering-20261210/manifest.json), SHA-256 `20bb1f1d924a488b583f10fea50f2039aa994064c6bfc6cf6cd21415ede0f0d2`.

SHA-256 de l’audit : `09deb6365a09d3f5e7b141b8101084e8651adc83e908d295625e738e68b52741`. Aucun corpus, index, résiduel, bibliothèque native ou fichier massif de métadonnées n’est publié.
