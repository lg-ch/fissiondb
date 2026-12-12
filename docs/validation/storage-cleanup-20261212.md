# Nettoyage du stockage — 12 décembre 2026

L'utilisateur a demandé de retrouver au moins la moitié du NVMe disponible, puis a élargi le périmètre aux anciens projets, index, jeux de données, modèles et caches, avec conservation des sessions Codex. Les sources Git et les résultats de benchmark sont conservés.

## Résultats publiés vérifiés

Le commit `49521bcbf92eb4773299b3bcc7a2be43bc005364`, poussé sur `origin/codex/release-integration`, contient les **1 516 fichiers des 17 manifestes prioritaires contrôlés**, avec taille et SHA conformes. Quatre petites preuves de construction DEEP1B USB avaient été exclues par la règle `build/` ; ce commit les ajoute avec les empreintes déjà inscrites dans le manifeste. Voir [l'audit](storage-cleanup-20261212/benchmark-publication-audit.json).

Git contient les rapports et preuves sélectionnées, pas toutes les bases ni tous les artefacts privés de `work/`. Les journaux, oracles, scripts et résultats bruts supplémentaires restent sur disque. Le nettoyage ne constitue pas un nouveau benchmark.

## Première phase terminée

458 fichiers ont été supprimés : anciennes bases privées BM25, anciens dérivés de cascade et packs Git temporaires abandonnés. Les packs Git indexés et l'historique restent intacts. Le volume alloué supprimé est **171 806 826 496 octets**. L'espace disponible est passé de **45 672 570 880 à 217 479 184 384 octets** au contrôle immédiat. Les sessions Codex, les index finaux 113M et DEEP1B et les fichiers du disque externe sont restés intacts pendant cette phase.

La [liste exacte](storage-cleanup-20261212/local-plan.json), le [journal des suppressions](storage-cleanup-20261212/local-deletions.jsonl) et le [résultat](storage-cleanup-20261212/local-result.json) sont conservés. Le contrôle de processus de cette phase a porté sur les processus accessibles à l'utilisateur ; les refus de visibilité sont consignés dans la preuve locale.

## Nettoyage élargi préparé

Le [script revu](storage-cleanup-20261212/reclaim.py) inventorie les gros fichiers dans des racines explicites, conserve code, Git, sessions Codex, rapports et résultats, évite les liens symboliques et les fichiers ouverts, et ne compte les groupes de liens physiques que lorsque tous leurs chemins sont admissibles. Les contrôles sont décrits dans [la preuve de vérification](storage-cleanup-20261212/cleanup-script-checks.json).

L'exécution administrateur est nécessaire pour les anciennes données sous `/root`. Elle doit produire son plan durable et son journal avant les suppressions, puis s'arrêter à **50 % du volume total disponibles, plus 5 Go de marge**. Les données finales 113M et DEEP1B sont traitées après les anciens payloads si le seuil nécessite aussi leur suppression. Certains poids sont des checkpoints d'entraînement et ne sont pas présumés téléchargeables à nouveau.

À ce stade, le seuil de 50 % n'est pas encore atteint. Les preuves exactes d'exécution administrateur seront conservées sous `work/storage-cleanup-20261212/admin-*/` et la synthèse sera ajoutée après contrôle effectif.
