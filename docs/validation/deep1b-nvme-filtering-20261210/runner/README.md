# Comparaison DEEP1B sur NVMe : contrat de préparation

Le runner compare les bibliothèques ancienne/nouvelle/nouvelle/ancienne (ABBA)
sur les mêmes 1 000 000 000 vecteurs DEEP en 96 dimensions. Le réglage est
2048 probes, 400 reranks, top 10 ; aucune calibration nouvelle ni adaptation
après validation. Les 64 requêtes de validation et leur oracle exact viennent
de la baseline USB. Chaque passe commence par les 16 premières requêtes de
calibration du panel original, distinctes de toute validation.

Chaque passe utilise un processus et un cgroup neufs : 4 000 000 000 octets au
total, cache compris, zéro swap, CPU 5, un thread, O_DIRECT pour les résiduels.
Le cache des dix fichiers servis est évincé avant ouverture ; mincore doit
confirmer zéro page résidente. Les hashes, l'éviction, l'ouverture et l'audit
sont hors des latences servies mais inclus dans la mémoire du cgroup.

La migration NVMe doit être terminée et vérifiée par SHA, avec son reçu
indépendant. Les identités cibles sont nouvelles et ne remplacent jamais le
binding USB. Quatre banques d'overlay sont créées avant le gel : des liens
physiques vers l'unique fichier de tags NVMe et des copies privées des petits
journaux/schémas. Tous les liens sont créés avant capture des ctime. Chaque
banque est ouverte et refermée pendant la préparation hors mesures pour
terminer la liaison native de l'en-tête aux métadonnées. L'en-tête doit rester
64 octets sans enregistrement ; une seconde ouverture doit être stable. Les
identités et SHA sont ensuite gelés dans un nouveau binding.

Le rapport compare exactement IDs, bits de scores float32, candidats,
cardinalités des filtres, recall et oracle entre les quatre passes et la
baseline USB. Toute différence échoue explicitement, même si les latences
s'améliorent. Les compteurs de phase du nouveau filtre sont lus après le timer
de recherche. L'ancienne bibliothèque n'ayant pas ces compteurs, leur valeur
est absente, jamais assimilée à zéro. Le compteur natif commun de construction
du masque est publié séparément en delta.

Les mesures USB gardent leur statut d'échec terminal documenté et leurs
agrégats récupérés indépendamment. Cette comparaison NVMe constitue une
nouvelle qualification, sans réécriture des preuves antérieures. Le contrôle
CRUD1B demeure distinct et attend le candidat exact retenu.

La préparation et les tests de contrat ne démarrent aucune mesure. La campagne
nécessite un lancement explicite après revue et après arrêt de toute charge
lourde locale (copies, compilation, tests natifs, archive).

Le coordinateur léger doit porter un nom d'unité `production-deep1b-nvme-campaign-*`,
sans préfixe `fission-`. Le garde scellé refuse les autres unités `fission-*`
actives ; les quatre workers portent ce préfixe et restent ainsi détectables.
Le coordinateur vérifie cette convention avant de lancer un worker. Aucun
processus réellement mesuré n'est ajouté à une liste d'exceptions.

Après gel du binding, aucun nouveau lien physique ne doit être ajouté aux
vecteurs, résiduels ou tags : cela changerait ctime/nlink et invaliderait la
qualification. Le CRUD ultérieur utilise une copie privée des tags.
