"""Import complete, verified submission runs while preserving existing entries."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import subprocess

import publication_checks
import run_compatibility


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', required=True)
    parser.add_argument('--repository', type=Path, required=True)
    parser.add_argument('--run', type=Path, action='append', required=True)
    args = parser.parse_args()
    root = args.repository.resolve()
    content = Path(__file__).resolve().parent / 'content'
    models = read(content / 'models.json')
    rows = read(content / 'results.json')['rows']
    tracks = read(content / 'tracks.json')
    by_dataset = {t['benchmark_id']: t for t in tracks}
    model = read(root / 'model.json')
    model.update(runtime=read(root / 'runtime.mjwarp.json'),
                 admission=read(root / 'admission.mjwarp.json'),
                 checkpoint_origin=read(root / 'validation/checkpoint-origin.json'))
    model['evaluation_source_sha256'] = run_compatibility.model_sources(
        root, model['runtime']['tensor_entrypoint'])
    core = root / 'MotionChallenge-Core'
    revision = subprocess.check_output(['git', '-C', str(core), 'rev-parse', 'HEAD'], text=True).strip()
    model['evaluation_core_revision'] = revision
    manifest = read(content / 'evaluation-source.json')
    pinned = {'source_sha256': run_compatibility.core_sources(core),
              'repository': 'https://github.com/MotionChallenge-Project/MotionChallenge-Core',
              'commit': revision}
    registered = manifest.setdefault('revisions', {}).get(revision)
    if registered is not None and registered != pinned:
        raise ValueError('Evaluator revision is already registered with different sources')
    manifest['revisions'][revision] = pinned
    native = read(root / 'native-sources.json')
    for name, expected in native['files_sha256'].items():
        if digest(root / 'vendor/HoloMotion' / name) != expected:
            raise ValueError('Author source checksum mismatch: ' + name)
    inference = read(root / 'validation/independent-inference-4096.json')
    package = read(root / 'validation/package-inference-4096.json')
    for report in (inference, package):
        if report.get('status') != 'passed' or report['checkpoint_sha256'] != model['runtime']['weights_sha256']:
            raise ValueError('Inference verification failed')
        for name, expected in report['loaded_policy_source_sha256'].items():
            if native['files_sha256'].get(name) != expected:
                raise ValueError('Loaded inference source mismatch: ' + name)
    pending = []
    datasets = set()
    for directory in args.run:
        result_path = directory / 'result.json'
        result, runtime = read(result_path), read(directory / 'runtime.json')
        verification = read(directory / 'verification.json')
        result_digest = digest(result_path)
        dataset = result['dataset']
        if dataset in datasets:
            raise ValueError('Duplicate submission dataset')
        datasets.add(dataset)
        track = by_dataset[dataset]
        if result['status'] != 'unverified_full_rollout' or not result['traces_recorded']:
            raise ValueError('Not a complete traced rollout')
        if verification['verification'] != 'independent_cpu_trace_recomputation_passed' or verification['result_sha256'] != result_digest:
            raise ValueError('Trace verification does not match result')
        if digest(directory / 'runtime.json') != result['runtime_sha256']:
            raise ValueError('Runtime snapshot hash mismatch')
        if digest(directory / 'protocol.json') != result['protocol_sha256']:
            raise ValueError('Protocol snapshot hash mismatch')
        if len(result['clips']) != track['clip_count'] or len({c['name'] for c in result['clips']}) != track['clip_count']:
            raise ValueError('Incomplete or duplicate motion cohort')
        run_compatibility.validate_run(result, runtime, model, manifest)
        evidence = {k: result[k] for k in ('protocol_id', 'protocol_sha256', 'checkpoint_sha256',
            'runtime_sha256', 'source_sha256', 'adapter_sha256', 'converted_weights_sha256',
            'dataset_identity', 'engine', 'control_period_s', 'physics_dt_s', 'summary', 'timing', 'traces')}
        comparison = read(root / f'validation/{dataset}-author-comparison.json')
        if comparison['rerun_result_sha256'] != result_digest:
            raise ValueError('Author comparison belongs to another run')
        evidence.update(checkpoint_origin=model['checkpoint_origin'], result_sha256=result_digest,
            clips=len(result['clips']), verification=verification, runtime_snapshot=runtime,
            inference_admission=model['admission'], inference_admission_sha256=digest(root / 'admission.mjwarp.json'),
            evaluation_core_revision=revision, author_source_manifest=native,
            independent_inference=inference, package_inference=package,
            author_comparison={k: comparison[k] for k in ('issue', 'author_result_sha256', 'rerun_result_sha256', 'success', 'completion')})
        evidence['author_comparison']['metrics'] = {k: {f: v[f] for f in ('unit', 'author', 'rerun', 'delta')}
                                                   for k, v in comparison['metrics'].items()}
        summary = result['summary']
        filename = args.model + '.' + dataset + '.json'
        row = dict(model=args.model, label=model['display_name'], version=model['version'],
            organization=model['organization'], controller_type=model['controller_type'],
            icon=model['icon'], icon_label=model['icon_label'], benchmark_id=dataset,
            benchmark_label=track['benchmark_label'], robot_id=track['robot_id'], track_id=track['id'],
            termination_mode='unified', failed=track['clip_count']-summary['success_count'],
            passed=summary['success_count'], total=track['clip_count'], completion_pct=100*summary['completion'],
            evidence_file=filename, verification=verification['verification'])
        for span, prefix in [('full', 'full_'), ('prefix', '')]:
            for name, value in summary[span].items():
                if not math.isfinite(value):
                    raise ValueError('Nonfinite metric')
                row[prefix+name] = value
        pending.append((filename, evidence, row))
    # Validate all candidate content in isolation before replacing any live data.
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory() as temporary:
        staged = Path(temporary) / 'content'
        shutil.copytree(content, staged)
        write(staged / 'evaluation-source.json', manifest)
        models[args.model] = model
        rows = [r for r in rows if not (r['model'] == args.model and r['benchmark_id'] in datasets)]
        for filename, evidence, row in pending:
            path = staged / 'evidence' / filename
            write(path, evidence)
            row['evidence_sha256'] = digest(path)
            rows.append(row)
        publication_checks.validate(staged, rows, models, tracks)
        for filename, _, _ in pending:
            shutil.copy2(staged / 'evidence' / filename, content / 'evidence' / filename)
        write(content / 'evaluation-source.json', manifest)
        write(content / 'models.json', models)
        write(content / 'results.json', {'rows': rows})
    print(json.dumps({'model': args.model, 'datasets': sorted(datasets), 'total_results': len(rows), 'core_commit': revision}))


if __name__ == '__main__':
    main()
