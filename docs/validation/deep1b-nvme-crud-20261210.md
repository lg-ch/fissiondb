# CRUD et Fission sur DEEP1B, NVMe — 10 décembre 2026

**Les 30 contrôles fonctionnels ont passé sur une base de 1 000 000 000 vecteurs DEEP de dimension 96.** Le test a inséré 163 éléments réutilisant des vecteurs existants, modifié des vecteurs et leurs catégories/dates, supprimé deux éléments et vérifié la persistance après une fermeture/réouverture normale. Six splits Fission se sont terminés, sans préparation ni cellule en attente. L’audit indépendant est également PASS.

Le test suit la [comparaison ABBA sur NVMe](deep1b-nvme-filtering-20261210.md), après audit PASS et sortie effective de ses quatre workers et de son coordinateur. Il utilise la même bibliothèque candidate a2, SHA `96a461c8b749d87157e63d96a4f79789a438195a95336062d251be3af124608a`, avec 2 048 probes, rerank 400 et un contexte de 1 Go. Le service neuf était limité à 4 000 000 000 octets, sans swap, un CPU (CPU 5, quota 100 %). Il est sorti avec succès, code 0, invocation `34bf94ca0e404d7f85a97196dc2c2e78`, entre 22:33:47 et 22:33:55 UTC.

| Contrôle | Résultat observé |
|---|---|
| Insertions, lot et insertion après checkpoint | 163 IDs nouveaux, de 1 000 000 000 à 1 000 000 162 |
| Modification de vecteur, catégorie et date | Éléments live et éléments de la base vérifiés ; ancienne métadonnée exclue |
| Dates exactes | Deux microsecondes adjacentes au-delà de 2^53 restent distinctes ; borne basse incluse et borne haute exclue |
| Métadonnée absente | Suppression/restauration de date et effacement des métadonnées vérifiés |
| Suppression et idempotence | IDs 19 et 1 000 000 000 supprimés ; suppression répétée, conflit de clé et absence de résurrection après retry vérifiés |
| Fission et réouverture | 6 splits ; 1 000 000 163 IDs alloués, 2 supprimés, 163 reçus d’idempotence conservés |
| Mémoire | RSS maximal 769 941 504 octets ; pic cgroup 1 810 456 576 octets, cache et ouverture/fermeture compris |
| OOM / swap | Aucun OOM ; aucun swap |

Quatre recherches de catégorie/date portent sur des filtres admettant environ **454,5 millions d’IDs**, sans restriction à une petite liste d’IDs. Les compteurs natifs prouvent le passage par l’export du masque (15 259 conteneurs). Une modification des seules métadonnées, avec des valeurs identiques, conserve exactement les IDs ordonnés, les bits des scores, le nombre d’entrées examinées et la cardinalité du filtre. Le remplacement du vecteur de l’ID 23 retire une entrée du masque figé et retrouve cet ID dans la recherche live. L’ID 19 supprimé n’apparaît plus. Pour chaque recherche, les dix résultats sont uniques, les scores finis et décroissants, et tous les résultats satisfont les catégories, dates, présences et exclusions prévues.

Après la fermeture du worker, l’audit a recalculé les scores des résultats larges à partir des lignes FP16 servies et du remplacement déclaré pour l’ID 23 : erreur absolue maximale **1,675 × 10⁻⁷**, sous le seuil de 2 × 10⁻⁶. Cette lecture ciblée a lu 8 448 octets. Les autres contrôles utilisent des prédicats ciblés, parfois des IDs autorisés, pour vérifier la fonctionnalité.

Pour éviter une copie supplémentaire des 4 436 576 200 octets de tags, la préparation avait créé un cinquième lien physique **avant** le gel des identités ABBA. L’overlay CRUD possède son journal, ses lignes live et son état Fission propres ; seuls les tags figés partagent l’inode, ouvert en lecture seule par le moteur. Leur identité complète, nombre de liens compris (`nlink=6`), reste inchangée après CRUD. Le binding de tous les fichiers servis par ABBA a été revérifié après fermeture et reste intact. Aucun lien supplémentaire, copie lourde ni hash intégral des tags n’a été effectué pendant CRUD. Le SHA de transfert provient du flux source avec `fsync` ; conformément à l’amendement de stockage, il n’y a pas eu de relecture intégrale indépendante de la destination. Le moteur vérifie les checksums des payloads qu’il lit.

La réserve de 50 Go a passé à l’admission et au contrôle final du worker. Un relevé ultérieur a constaté 49 109 377 024 octets disponibles, sous cette réserve. Les nouveaux fichiers appartenant au CRUD, hors tags partagés, occupaient seulement 643 072 octets : l’autre consommation du système de fichiers n’est pas attribuée par cet audit. Ce constat est conservé dans [la preuve disque après exécution](deep1b-nvme-crud-20261210/post-run-disk-a2.json).

Ce résultat qualifie **CRUD, filtres et splits Fission sur cet overlay privé adossé à DEEP1B 96d**. Il ne mesure pas un débit d’ingestion soutenu, une latence de production sous ingestion concurrente, le recall ANN, un arrêt forcé ou une réplication distribuée. Il ne remplace pas les validations MS MARCO 113M de dimension 1024. L’exclusion des lecteurs est ponctuelle et limitée aux processus inspectables, avec les accès refusés divulgués dans les preuves.

Preuves : [rapport brut](deep1b-nvme-crud-20261210/result/report.json), [journal des 21 opérations](deep1b-nvme-crud-20261210/result/operations.jsonl), [audit indépendant](deep1b-nvme-crud-20261210/audit-a2.json), [protocole](deep1b-nvme-crud-20261210/protocol-a2.json) et [manifest des 24 fichiers sélectionnés](deep1b-nvme-crud-20261210/manifest.json), sans base, vecteurs ni binaire natif. SHA du manifest : `0ac86748dc47d4baf206d8e8e5c326d566e3a661a3a6aa10c077613b2163ccd8`.
