# Contrôle mémoire séparé des pilotes DEEP — 6 décembre 2026

Les contrôles après éviction vérifiée retrouvent **exactement les IDs et scores** des 64 requêtes de validation à chaque taille. Ils utilisent les réglages déjà gelés et la bibliothèque d’origine ; **aucune calibration, latence servie ou QPS n’est mesuré à nouveau**. Les deux recalls et les latences des [pilotes initiaux](deep-pilots-20261206.md) restent inchangés.

| Corpus DEEP96d | Probes / reranks | Requêtes vérifiées | Pic RSS | Pic cgroup après fermeture | Swap / OOM |
| --- | ---: | ---: | ---: | ---: | --- |
| 1 000 000 vecteurs | 128 / 400 | 64 | 51 081 216 octets | **130 629 632 octets** | 0 / 0 |
| 10 000 000 vecteurs | 256 / 400 | 64 | 70 103 040 octets | **235 761 664 octets** | 0 / 0 |

Chaque contrôle emploie un nouveau cgroup plafonné à 4 000 000 000 octets, sans swap, sur le CPU 5, avec un thread natif. Il crée un overlay privé contenant une copie des seules métadonnées ; la base, l’index et le résiduel restent partagés en lecture seule. La bibliothèque est celle des recherches initiales, SHA `d82b54d4015a72c2a502366656b06f7694f35a4dbdfa73cb972aa1e8c6f2eb0e`.

Après les vérifications des sources et avant l’import du moteur puis son ouverture, le runner applique `POSIX_FADV_DONTNEED` aux seuls fichiers servis : base FP16, résiduel, ancres, offsets, échelle, petits descripteurs, blocs lorsqu’ils existent, et métadonnées privées. Les copies privées ont été synchronisées pendant la préparation. Une inspection `mincore` de mappings `PROT_NONE`, par fenêtres de 64 Mio, confirme **zéro page résidente pour chacun de ces fichiers**, sans lire leurs données. Le contrôle échoue si une page reste résidente. Les [preuves d’éviction 1M](deep-pilot-memory-20261206/pilot1m/eviction.json) et [10M](deep-pilot-memory-20261206/pilot10m/eviction.json) donnent les pages et tailles exactes.

Les 64 requêtes passent ensuite une fois avec leurs prédicats catégorie/date d’origine. IDs et scores doivent être identiques, dans le même ordre, aux premières passes des pilotes publiés. Le runner ne conserve aucun chronomètre de service et ne calcule aucun nouveau réglage. La fermeture du contexte et de l’index précède le relevé terminal ; les contrôles d’identité et les petits SHA sont également revérifiés. Le pic englobe l’ouverture, les requêtes et ces vérifications dans le nouveau cgroup. Les [rapports 1M](deep-pilot-memory-20261206/pilot1m/report.json) et [10M](deep-pilot-memory-20261206/pilot10m/report.json) conservent les relevés intermédiaires et après fermeture.

Ces chiffres corrigent le manque de preuve sur le **cache des payloads moteur** des pilotes initiaux ; ils ne réécrivent pas leurs observations. Les pages de l’interpréteur et des bibliothèques partagées peuvent rester chargées à d’autres cgroups. La vérification de résidence est ponctuelle ; elle ne constitue pas un verrou global sur tous les lecteurs du système. La conversion 1B pouvait progresser en parallèle sur un autre CPU : aucune conclusion de latence ou de débit ne doit être tirée de ces contrôles mémoire. Aucun comportement ni budget mémoire à 1B n’est extrapolé.

Le relevé `memory.peak` du worker avant sortie est utilisé. Les propriétés `MemoryPeak` de l’unité systemd après sa sortie peuvent ne représenter que le reliquat de l’unité ; elles sont archivées séparément et ne remplacent pas le relevé du worker. Les deux workers se sont terminés avec le code 0, puis leurs unités déjà sorties ont été arrêtées.

Le [runner autonome](deep-pilot-memory-20261206/pilot_memory_control.py), les contrats, les réponses brutes et les états terminaux sont conservés dans le [manifest](deep-pilot-memory-20261206/manifest.json), sans corpus, index, résidus ou métadonnées volumineuses.
