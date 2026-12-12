# Nettoyage du stockage — 12 décembre 2026

**Objectif atteint : 1.984 To disponibles, soit 50.41 % du NVMe de 3.936 To.** Les deux phases ont retiré 1.939 To alloués dans 2614 fichiers. Le volume alloué supprimé et le gain net disponible sont mesurés séparément ; le système de fichiers continue de recevoir les écritures ordinaires pendant le nettoyage.

L'utilisateur a demandé de retrouver au moins la moitié du NVMe disponible, puis a élargi le périmètre aux anciens projets, index, jeux de données, modèles et caches, avec conservation des sessions Codex. L'accès administrateur a été exécuté par l'utilisateur dans son terminal.

## Résultats de benchmark conservés

Le commit `49521bcbf92eb4773299b3bcc7a2be43bc005364`, poussé sur `origin/codex/release-integration`, contient les **1 516 fichiers des 17 manifestes prioritaires contrôlés**, avec taille et SHA conformes. Quatre petites preuves de construction DEEP1B USB avaient été exclues par la règle `build/` ; ce commit les ajoute avec les empreintes déjà inscrites dans le manifeste. Voir [l'audit](storage-cleanup-20261212/benchmark-publication-audit.json).

Git contient les rapports et preuves sélectionnées, pas toutes les bases ni tous les artefacts privés de `work/`. Les journaux de mesure, oracles, scripts et résultats bruts supplémentaires restent sur disque. Le nettoyage ne constitue pas un nouveau benchmark et aucune mesure n'a été remplacée.

## Suppressions et espace constaté

| Contrôle | Disponible |
|---|---:|
| Avant la première phase | 45.673 Go |
| Après les 458 suppressions initiales | 217.479 Go |
| Après le nettoyage administrateur | 1984.103 Go |
| Vérification finale | 1984.101 Go |

La première phase a supprimé d'anciennes bases BM25, des dérivés de cascade et des packs Git temporaires abandonnés, soit **171 806 826 496 octets alloués**. Les packs Git indexés et l'historique sont conservés. [Liste exacte](storage-cleanup-20261212/local-plan.json), [journal](storage-cleanup-20261212/local-deletions.jsonl), [résultat](storage-cleanup-20261212/local-result.json).

La phase administrateur a supprimé **2156 fichiers**, représentant **1766885658624 octets alloués**, dans les racines prévues : anciens index/datasets, poids de modèles et caches. Certains poids étaient des checkpoints d'entraînement ; ils ne sont pas présumés téléchargeables à nouveau. Le script s'est arrêté automatiquement au seuil de 50 % disponibles plus 5 Go de marge ; le dernier groupe de fichiers peut dépasser ce seuil.

Le dernier DEEP1B sur NVMe est conservé. La base vectorielle MS MARCO 113M et son résiduel final ont été retirés : leurs mesures et preuves restent conservées, mais rejouer ces benchmarks nécessitera de restaurer ou reconstruire les données correspondantes. Le disque externe n'a pas été nettoyé.

## Vérification

Le [script revu](storage-cleanup-20261212/reclaim.py) a consigné un plan durable avant suppression, exclu les liens symboliques, vérifié le périphérique et les identités des fichiers, puis contrôlé les fichiers ouverts et mappings avant chaque groupe. Les liens physiques n'ont été supprimés que lorsque tous leurs chemins avaient été inventoriés comme admissibles. Aucun processus n'était inaccessible lors du contrôle initial administrateur et aucun fichier ciblé n'était ouvert. Ce contrôle reste ponctuel ; ce n'est pas un verrou global sur l'ensemble des consommateurs.

Le journal privilégié consigne toutes les suppressions réussies et concorde avec le plan et les totaux. Le contrôle ultérieur sans privilèges confirme l'absence de 1872 chemins ; 284 chemins restent inobservables à cet utilisateur en raison des droits des répertoires parents. Aucun chemin contrôlable n'est encore présent. Aucun chemin de session Codex, Git, code source ou résultat JSON/JSONL/CSV/NPZ n'a été supprimé. Les dossiers de sessions courantes, sessions archivées et état de l'application Codex conservent leurs inodes. Leurs contenus n'ont pas été lus pour cet audit.

La [synthèse finale](storage-cleanup-20261212/final-summary.json) contient les volumes par racine, les contrôles et les SHA des preuves exactes conservées localement sous `work/storage-cleanup-20261212/admin-20261212T084229/`. Les [contrôles du script](storage-cleanup-20261212/cleanup-script-checks.json) et le manifeste de publication complètent ces preuves.

L’[audit indépendant final](storage-cleanup-20261212/final-independent-audit.json) est PASS : plan/journal/bilan concordants, dix payloads/alias DEEP1B d’identité inchangée et 1 533 blobs de publication (manifestes compris) inchangés dans le HEAD suivant.
