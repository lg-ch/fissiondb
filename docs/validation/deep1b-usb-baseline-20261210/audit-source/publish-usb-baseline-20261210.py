#!/usr/bin/env python3
"""Publish audited, selected small DEEP1B USB baseline proofs; no native work."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import time

W = Path(__file__).resolve().parent
ROOT = W.parents[2]
NAME = 'deep1b-usb-baseline-20261210'
DEST = ROOT / 'docs/validation' / NAME
REPORT = DEST.with_suffix('.md')


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for data in iter(lambda: f.read(1024 * 1024), b''):
            h.update(data)
    return h.hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2, allow_nan=False); stream.write('\n'); stream.flush(); os.fsync(stream.fileno())


def fr(value, places=3):
    return f'{value:,.{places}f}'.replace(',', ' ').replace('.', ',')


def main():
    proof = W / 'full1b-evaluation-a1'
    measure = W / 'full1b-measure-20261210-a1'
    launch = W / 'full1b-launch-20261210-a1'
    audit = read(launch / 'audit.json'); original = read(measure / 'report.json')
    assert audit['status'] in ('pass', 'raw_measurements_audited_terminal_binding_failed')
    assert sha(measure / 'report.json') == audit['hashes'][str(measure / 'report.json')]
    recovery = audit['status'] == 'raw_measurements_audited_terminal_binding_failed'
    report = read(launch / 'recovered-measurements.json') if recovery else original
    if recovery:
        assert sha(launch / 'recovered-measurements.json') == audit['hashes'][str(launch / 'recovered-measurements.json')]
    assert not DEST.exists() and not REPORT.exists(), 'Preserve existing publication'
    protocol = read(proof / 'protocol.json'); prep = read(proof / 'preparation.json')
    oracle = read(proof / 'oracle-filtered/oracle.json')
    selected = []
    for folder, names, prefix in (
        (proof, ['protocol.json', 'binding.json', 'preparation.json', 'metadata-ready.json', 'cases.json',
                 'query-vectors.npy', 'truth.npz', 'oracle-copy.json'], 'preparation'),
        (proof / 'oracle-filtered', ['oracle-contract.json', 'oracle.json'], 'oracle'),
        (measure, ['measurement-contract.json', 'pre-open-eviction.json', 'calibration-progress.json', 'calibration.jsonl',
                   'report.json', 'terminal-memory.json'], 'measurement'),
        (launch, ['admission.json', 'launch.json', 'runtime-observation.json', 'terminal-unit.json', 'audit.json'], 'launch'),
        (W / 'full1b-prepare-controller-a1', ['contract.json', 'build-admission.json', 'launch.json', 'state.json'], 'preparation-controller'),
        (W, ['build1b-a3-contract.json', 'build1b-a3-admission.json', 'build1b-a3-launch.json', 'build1b-a3-state.json'], 'build'),
    ):
        for name in names:
            selected.append((folder / name, Path(prefix) / name))
    for name in ('frozen.json', 'queries.jsonl'):
        if (measure / name).exists():
            selected.append((measure / name, Path('measurement') / name))
    if recovery:
        for name in ('recovered-measurements.json', 'live-header-binding-diagnostic.json', 'terminal-live-log-diagnostic.json',
                     'terminal-live.log', 'reconstructed-pre-open-live.log', 'terminal-journal.txt'):
            selected.append((launch / name, Path('launch') / name))
        selected.append((W / 'native-a1/src/anchor_live.c', Path('sealed-native-source/anchor_live.c')))
    for name in ('audit1b-20261210.py', 'publish-usb-baseline-20261210.py'):
        selected.append((W / name, Path('audit-source') / name))
    # Preserve the actual sealed Python sources, but not any native binary/data payload.
    for path, digest in protocol['source_sha256'].items():
        source = Path(path)
        assert sha(source) == digest, 'Sealed source changed'
        selected.append((source, Path('sealed-source') / source.relative_to(ROOT)))
    assert len({str(target) for _, target in selected}) == len(selected)
    for source, target in selected:
        assert source.is_file() and source.stat().st_size <= 2_000_000, 'Unexpected large proof: ' + str(source)
    DEST.mkdir()
    manifest = []
    for source, relative in selected:
        target = DEST / relative; target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        digest = sha(source); assert sha(target) == digest
        manifest.append(dict(path=str(relative), bytes=target.stat().st_size, sha256=digest, source=str(source)))
    manifest_path = DEST / 'manifest.json'
    save(manifest_path, dict(scope='Selected small proofs only; no corpus, native binary, index, residual or mutable overlay payload',
                             files=manifest, created_ns=time.time_ns()))
    m = report['memory']
    if report['status'] in ('complete', 'raw_measurements_audited_terminal_binding_failed'):
        conclusion = (f"Les 128 mesures de validation sur 64 requêtes distinctes donnent un recall@10 de **{fr(report['recall'] * 100, 5)} %** "
                      f"et une latence servie p95 de **{fr(report['served_ms']['p95'] / 1000)} s**. "
                      f"La cible de recall de 98 % est {'atteinte' if report['validation_target_met'] else 'manquée'} ; "
                      f"la cible de p95 à 400 ms est {'atteinte' if report['served_p95_target_met'] else 'manquée'}. "
                      "Aucun réglage n’a été adapté aux résultats de validation.")
        rows = ['| Passe | Mesures | Recall@10 | Médiane servie | p95 servi |', '|---|---:|---:|---:|---:|']
        for p in report['passes']:
            rows.append(f"| Retained {p['repeat'] + 1} | {p['served_ms']['count']} | {fr(p['recall'] * 100, 5)} % | {fr(p['served_ms']['median'] / 1000)} s | {fr(p['served_ms']['p95'] / 1000)} s |")
        rows.append(f"| Regroupées | 128 | {fr(report['recall'] * 100, 5)} % | {fr(report['served_ms']['median'] / 1000)} s | {fr(report['served_ms']['p95'] / 1000)} s |")
        measurements = '\n'.join(rows)
        throughput = ('Le temps d’ouverture et le débit QPS en boucle fermée ne sont pas publiés : leurs agrégats ont été remplacés par le rapport d’échec terminal et ne sont pas reconstructibles exactement depuis les lignes brutes.' if recovery else
                      f"Le débit séquentiel observé vaut **{fr(report['closed_loop']['qps'])} requête/s**, sur {fr(report['closed_loop']['elapsed_seconds'])} secondes. "
                      "Cet intervalle inclut les recherches, les contrôles côté client, la sérialisation JSON, flush et fsync. "
                      "Il ne mesure ni l’ingestion ni une capacité multi-client.")
    else:
        conclusion = 'La grille entière ne franchit pas le seuil de calibration de 99 %. Aucune requête de validation n’a été exécutée ; aucun résultat de validation n’est revendiqué.'
        measurements, throughput = '', ''
    calibration = ['| Probes | Recall de calibration | Médiane | p95 |', '|---:|---:|---:|---:|']
    for c in report['calibrations']:
        calibration.append(f"| {c['nprobe']} | {fr(c['recall'] * 100, 5)} % | {fr(c['latency_ms']['median'] / 1000)} s | {fr(c['latency_ms']['p95'] / 1000)} s |")
    selected_text = (f"Le premier budget atteignant les 99 % de recall de calibration est **{report['chosen']['nprobe']} probes / 400 reranks** ; "
                     "il a été gelé avant l’ouverture de la validation.") if report['chosen'] else 'Aucun budget n’a été sélectionné.'
    incident = ("**Statut : mesures brutes récupérées et auditées après échec terminal ; le protocole n’est pas déclaré réussi.** "
                "Après les 128 recherches, le contrôle d’intégrité a rejeté le SHA modifié de `live.log`. Le diagnostic prouve une unique modification : "
                "les huit derniers octets de l’en-tête de 64 octets passent de zéro au hash de l’en-tête des métadonnées. "
                "C’est la liaison durable prévue par le moteur au premier open après ajout des métadonnées, sans ajout de document ni d’enregistrement au journal. "
                "Une copie reconstruite avec ces huit octets à zéro retrouve exactement le SHA initial scellé ; tous les autres petits SHA et les trois grandes identités restent identiques. "
                "Le rapport original `status=failed` et la sortie système 1 sont conservés sans modification. Les agrégats ci-dessous sont recalculés séparément depuis les lignes brutes."
                if recovery else 'Le worker et l’audit indépendant sont terminés sans erreur technique.')
    score_audit_text = ('L’audit indépendant de récupération a relu les vecteurs FP16 retournés après la fermeture du worker' if recovery else
                        'L’audit de scores du worker a relu les vecteurs FP16 après les chronométrages')
    text = f"""# DEEP1B — référence USB du 10 décembre 2026

{incident}

{conclusion}

Cette mesure porte réellement sur **1 000 000 000 vecteurs DEEP en 96 dimensions**, normalisés puis servis en FP16, sur la **DGX GB10 avec les données et l’index sur SSD USB**. Elle est distincte du corpus sémantique de 113 520 750 vecteurs en 1024 dimensions. Elle ne démontre ni les performances du milliard en 1024 dimensions, ni celles d’un déploiement distribué ou sur NVMe.

## Contrat et qualité

Un seul client et un seul thread natif exécutent les recherches sur **CPU 5**, sous une limite totale de **4 000 000 000 octets** sans swap. La limite réellement arrondie par le noyau vaut {m['memory.max']:,} octets. MemoryHigh est illimité. Les filtres combinent deux catégories synthétiques, des fenêtres de 7, 30, 90 ou 180 jours, et des dates absentes pour les IDs divisibles par 11. Les comparaisons de dates utilisent des entiers en microsecondes.

Le panel comprend 64 requêtes de calibration et 64 requêtes indépendantes de validation. Les 80 requêtes déjà utilisées dans les pilotes 1M/10M sont exclues. L’oracle exact a parcouru le milliard complet et calcule le cosinus en float64 des mêmes lignes FP16 servies. Il est terminé en {fr(oracle['elapsed_seconds'])} secondes, hors latences servies. Il ne s’agit pas d’une extrapolation.

{selected_text}

{chr(10).join(calibration)}

## Validation retenue et mémoire

{measurements}

{throughput}

Le pic RSS observé est **{m['rss_peak_bytes']:,} octets** ; le pic cgroup total est **{m['memory.peak']:,} octets**, cache compris. Ce dernier inclut l’éviction préalable, l’ouverture, les calibrations, les validations, l’audit des scores et la fermeture. Aucun OOM ni swap n’a été observé. Les événements `memory.events.max` ({m['memory.events']['max']}) indiquent une pression au plafond du cgroup, pas un OOM.

Avant ouverture, les dix fichiers servis ont reçu fsync et une éviction ciblée DONTNEED dans le cgroup neuf ; mincore a confirmé zéro page résidente pour chacun. Les deux passes sont ensuite retenues après calibration, sans éviction entre requêtes. L’éviction préalable ({fr(report['pre_open_eviction_seconds'])} s), l’ouverture, les références et l’audit sont exclus des latences servies.

## Audit et limites

L’audit indépendant recalcule les recalls et agrégats depuis les sorties brutes, vérifie les prédicats et cardinalités exactes, l’absence de requête pilote, le gel préalable et la sélection du premier budget admissible. Les IDs, scores et nombres de candidats des deux passes sont identiques. Les sources Python, la bibliothèque native et les petits artefacts sont liés par SHA, avec la seule exception d’en-tête documentée ci-dessus ; les gros fichiers conservent leurs identités. {score_audit_text} ; l’écart absolu maximal est de {report['score_max_absolute_error']:.12g}.

L’exclusion de lecteurs concurrents repose sur deux contrôles ponctuels des processus accessibles, avec les processus inaccessibles divulgués dans les preuves. Ce n’est pas une garantie d’exclusion globale continue. La préparation, l’oracle et les index sont des travaux offline ; leurs durées ne constituent pas un débit d’ingestion live. **Le contrôle CRUD1B n’a pas été lancé** : il est suspendu en attendant la coordination du correctif de filtrage et du placement NVMe. Les contrôles CRUD 1M/10M publiés restent distincts.

Cette référence USB est conservée avant toute nouvelle version du filtrage ou migration sur NVMe. Elle ne doit pas être remplacée par une estimation ou par les résultats d’un autre matériel.

## Preuves

- [Rapport original conservé]({NAME}/measurement/report.json), [mesures récupérées]({NAME}/launch/recovered-measurements.json), [diagnostic de l’en-tête]({NAME}/launch/live-header-binding-diagnostic.json).
- [Sorties de validation]({NAME}/measurement/queries.jsonl), [calibration]({NAME}/measurement/calibration.jsonl).
- [Audit indépendant]({NAME}/launch/audit.json), [unité terminale]({NAME}/launch/terminal-unit.json), [admission mémoire/cache]({NAME}/measurement/pre-open-eviction.json).
- [Protocole]({NAME}/preparation/protocol.json), [oracle exact]({NAME}/oracle/oracle.json), [manifest des {len(manifest)} preuves sélectionnées]({NAME}/manifest.json).

SHA-256 du manifest : `{sha(manifest_path)}`. Aucun corpus, index, résiduel, bibliothèque native ou overlay massif n’est publié.
"""
    # French spacing for byte counts while preserving numerical values.
    for value in (m['memory.max'], m['rss_peak_bytes'], m['memory.peak']):
        text = text.replace(f'{value:,}', f'{value:,}'.replace(',', ' '))
    with REPORT.open('x') as stream:
        stream.write(text); stream.flush(); os.fsync(stream.fileno())
    save(W / 'usb-baseline-publication-20261210.json', dict(status='published', report=str(REPORT), report_sha256=sha(REPORT),
         manifest=str(manifest_path), manifest_sha256=sha(manifest_path), selected_files=len(manifest),
         selected_bytes=sum(item['bytes'] for item in manifest), measurement_status=report['status'],
         crud1b='not launched; waiting for NVMe/filter coordination', created_ns=time.time_ns()))
    print(json.dumps(dict(report=str(REPORT), manifest_sha256=sha(manifest_path), selected_files=len(manifest))))


if __name__ == '__main__':
    main()
