# DEEP1B — référence USB du 10 décembre 2026

**Statut : mesures brutes récupérées et auditées après échec terminal ; le protocole n’est pas déclaré réussi.** Après les 128 recherches, le contrôle d’intégrité a rejeté le SHA modifié de `live.log`. Le diagnostic prouve une unique modification : les huit derniers octets de l’en-tête de 64 octets passent de zéro au hash de l’en-tête des métadonnées. C’est la liaison durable prévue par le moteur au premier open après ajout des métadonnées, sans ajout de document ni d’enregistrement au journal. Une copie reconstruite avec ces huit octets à zéro retrouve exactement le SHA initial scellé ; tous les autres petits SHA et les trois grandes identités restent identiques. Le rapport original `status=failed` et la sortie système 1 sont conservés sans modification. Les agrégats ci-dessous sont recalculés séparément depuis les lignes brutes.

Les 128 mesures de validation sur 64 requêtes distinctes donnent un recall@10 de **98,59375 %** et une latence servie p95 de **6,034 s**. La cible de recall de 98 % est atteinte ; la cible de p95 à 400 ms est manquée. Aucun réglage n’a été adapté aux résultats de validation.

Cette mesure porte réellement sur **1 000 000 000 vecteurs DEEP en 96 dimensions**, normalisés puis servis en FP16, sur la **DGX GB10 avec les données et l’index sur SSD USB**. Elle est distincte du corpus sémantique de 113 520 750 vecteurs en 1024 dimensions. Elle ne démontre ni les performances du milliard en 1024 dimensions, ni celles d’un déploiement distribué ou sur NVMe.

## Contrat et qualité

Un seul client et un seul thread natif exécutent les recherches sur **CPU 5**, sous une limite totale de **4 000 000 000 octets** sans swap. La limite réellement arrondie par le noyau vaut 3 999 997 952 octets. MemoryHigh est illimité. Les filtres combinent deux catégories synthétiques, des fenêtres de 7, 30, 90 ou 180 jours, et des dates absentes pour les IDs divisibles par 11. Les comparaisons de dates utilisent des entiers en microsecondes.

Le panel comprend 64 requêtes de calibration et 64 requêtes indépendantes de validation. Les 80 requêtes déjà utilisées dans les pilotes 1M/10M sont exclues. L’oracle exact a parcouru le milliard complet et calcule le cosinus en float64 des mêmes lignes FP16 servies. Il est terminé en 1 904,562 secondes, hors latences servies. Il ne s’agit pas d’une extrapolation.

Le premier budget atteignant les 99 % de recall de calibration est **2048 probes / 400 reranks** ; il a été gelé avant l’ouverture de la validation.

| Probes | Recall de calibration | Médiane | p95 |
|---:|---:|---:|---:|
| 128 | 88,59375 % | 1,247 s | 2,728 s |
| 256 | 94,21875 % | 1,477 s | 2,912 s |
| 512 | 96,87500 % | 2,006 s | 3,546 s |
| 1024 | 98,28125 % | 2,702 s | 4,451 s |
| 2048 | 99,06250 % | 4,166 s | 6,075 s |

## Validation retenue et mémoire

| Passe | Mesures | Recall@10 | Médiane servie | p95 servi |
|---|---:|---:|---:|---:|
| Retained 1 | 64 | 98,59375 % | 4,137 s | 5,814 s |
| Retained 2 | 64 | 98,59375 % | 4,141 s | 6,034 s |
| Regroupées | 128 | 98,59375 % | 4,138 s | 6,034 s |

Le temps d’ouverture et le débit QPS en boucle fermée ne sont pas publiés : leurs agrégats ont été remplacés par le rapport d’échec terminal et ne sont pas reconstructibles exactement depuis les lignes brutes.

Le pic RSS observé est **758 738 944 octets** ; le pic cgroup total est **3 999 997 952 octets**, cache compris. Ce dernier inclut l’éviction préalable, l’ouverture, les calibrations, les validations, l’audit des scores et la fermeture. Aucun OOM ni swap n’a été observé. Les événements `memory.events.max` (9869) indiquent une pression au plafond du cgroup, pas un OOM.

Avant ouverture, les dix fichiers servis ont reçu fsync et une éviction ciblée DONTNEED dans le cgroup neuf ; mincore a confirmé zéro page résidente pour chacun. Les deux passes sont ensuite retenues après calibration, sans éviction entre requêtes. L’éviction préalable (3,867 s), l’ouverture, les références et l’audit sont exclus des latences servies.

## Audit et limites

L’audit indépendant recalcule les recalls et agrégats depuis les sorties brutes, vérifie les prédicats et cardinalités exactes, l’absence de requête pilote, le gel préalable et la sélection du premier budget admissible. Les IDs, scores et nombres de candidats des deux passes sont identiques. Les sources Python, la bibliothèque native et les petits artefacts sont liés par SHA, avec la seule exception d’en-tête documentée ci-dessus ; les gros fichiers conservent leurs identités. L’audit indépendant de récupération a relu les vecteurs FP16 retournés après la fermeture du worker ; l’écart absolu maximal est de 3.42946374854e-07.

L’exclusion de lecteurs concurrents repose sur deux contrôles ponctuels des processus accessibles, avec les processus inaccessibles divulgués dans les preuves. Ce n’est pas une garantie d’exclusion globale continue. La préparation, l’oracle et les index sont des travaux offline ; leurs durées ne constituent pas un débit d’ingestion live. **Le contrôle CRUD1B n’a pas été lancé** : il est suspendu en attendant la coordination du correctif de filtrage et du placement NVMe. Les contrôles CRUD 1M/10M publiés restent distincts.

Cette référence USB est conservée avant toute nouvelle version du filtrage ou migration sur NVMe. Elle ne doit pas être remplacée par une estimation ou par les résultats d’un autre matériel.

## Preuves

- [Rapport original conservé](deep1b-usb-baseline-20261210/measurement/report.json), [mesures récupérées](deep1b-usb-baseline-20261210/launch/recovered-measurements.json), [diagnostic de l’en-tête](deep1b-usb-baseline-20261210/launch/live-header-binding-diagnostic.json).
- [Sorties de validation](deep1b-usb-baseline-20261210/measurement/queries.jsonl), [calibration](deep1b-usb-baseline-20261210/measurement/calibration.jsonl).
- [Audit indépendant](deep1b-usb-baseline-20261210/launch/audit.json), [unité terminale](deep1b-usb-baseline-20261210/launch/terminal-unit.json), [admission mémoire/cache](deep1b-usb-baseline-20261210/measurement/pre-open-eviction.json).
- [Protocole](deep1b-usb-baseline-20261210/preparation/protocol.json), [oracle exact](deep1b-usb-baseline-20261210/oracle/oracle.json), [manifest des 55 preuves sélectionnées](deep1b-usb-baseline-20261210/manifest.json).

SHA-256 du manifest : `089fa7c5b309330046e8b39fc6ed2086f660febc7f76c9d4f2c2143c86bee18e`. Aucun corpus, index, résiduel, bibliothèque native ou overlay massif n’est publié.
