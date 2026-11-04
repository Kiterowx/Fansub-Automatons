import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

from . import __version__, package_status
from . import work

VIDEO_EXTENSIONS = {'.mkv','.mp4','.avi','.mov','.ts','.m4v','.webm'}
SIGNALS = ['retimes','spectral','waveform','envelope']


def stem_for(source, operation):
    if operation in ('isolate', 'all', 'keyframes'):
        return source.stem
    return re.sub(r'(?i)^vocals_|_vocals$| - vocals$', '', source.stem)


def expected(stem, operation, format, video):
    names = []
    if operation in ('isolate', 'all'):
        names.append(f'{stem} - Vocals.{format}')
    operations = SIGNALS if operation in ('signals', 'all') else [operation]
    if 'waveform' in operations:
        names.append(f'{stem}.waveform.json')
    if 'envelope' in operations:
        names.append(f'{stem}_envelope.tsv')
    if 'retimes' in operations:
        names += [f'{stem}_Retimes_{name}' for name in ('30.txt','40.txt','50.txt','vad.tsv','flux.tsv')]
    if 'spectral' in operations:
        names.append(f'{stem}_Retimes_spectrum.tsv')
    if operation == 'keyframes' or operation in ('all', 'signals') and video:
        names.append(f'{stem}_keyframes.log')
    return names


def publish(outputs, destination, overwrite, folder):
    backup = folder / 'previous'
    backup.mkdir()
    recovery = folder / 'recovery-needed.json'
    if overwrite:
        recovery.write_text(json.dumps({'destination':str(destination), 'outputs':[p.name for p in outputs]}), encoding='utf-8')
    replaced, installed = [], []
    try:
        for source in outputs:
            target = destination / source.name
            if target.exists():
                if not overwrite or not target.is_file():
                    raise FileExistsError(f'Output already exists: {target}')
                shutil.move(target, backup / target.name)
                replaced.append(target)
            if overwrite:
                installed.append(target)
                shutil.move(source, target)
            else:
                with source.open('rb') as data, target.open('xb') as stream:
                    installed.append(target)
                    shutil.copyfileobj(data, stream)
                continue
    except BaseException:
        errors = []
        for target in installed:
            try:
                target.unlink(missing_ok=True)
            except OSError as error:
                errors.append(str(error))
        for target in replaced:
            try:
                shutil.move(backup / target.name, target)
            except OSError as error:
                errors.append(str(error))
        if errors:
            (folder / 'recovery-needed.json').write_text(json.dumps(errors), encoding='utf-8')
            raise RuntimeError(f'Could not restore every previous output. Recovery files retained in {folder}.')
        recovery.unlink(missing_ok=True)
        raise
    recovery.unlink(missing_ok=True)


def process(args):
    from fansub_automatons.runtime import home, device_preference, settings
    from .signals import generate, run, tool
    from fansub_automatons.media import environment
    os.environ.update(environment())
    source = args.input.expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError('Input must be a file.')
    video = args.video.expanduser().resolve(strict=True) if args.video else None
    if args.operation == 'keyframes' or args.operation == 'all' and source.suffix.lower() in VIDEO_EXTENSIONS and not video:
        video = source
    if video and not video.is_file():
        raise ValueError('Video must be a file.')
    destination = (args.output_dir or source.parent).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    stem = stem_for(source, args.operation)
    suffix = args.keyframe_suffix
    if not suffix or any(c in suffix for c in '/\\:*?"<>|'):
        raise ValueError('Invalid keyframe filename suffix.')
    names = expected(stem, args.operation, args.format, video)
    names = [stem + suffix if name == stem + '_keyframes.log' else name for name in names]
    for name in names:
        target = destination / name
        if target == source or video and target == video:
            raise ValueError('An output would overwrite an input.')
        if target.exists() and (not args.overwrite or not target.is_file()):
            raise FileExistsError(f'Output already exists: {target}. Use --overwrite to replace generated files.')
    tool('ffmpeg')
    if video:
        tool('SCXvid')
    started = time.perf_counter()
    parent = Path(tempfile.mkdtemp(prefix='chrono_audio_')) if not args.work_dir else None
    folder = work.initialize(args.work_dir or parent / 'work')
    environment = {}
    for name in ('NUMBA_CACHE_DIR','LIBROSA_CACHE_DIR','TORCHINDUCTOR_CACHE_DIR','TRITON_CACHE_DIR','HF_HOME'):
        environment[name] = os.environ.get(name)
        os.environ[name] = str(folder / 'cache' / name.lower())
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ['CUDA_MODULE_LOADING'] = 'LAZY'
    result = {'operation':args.operation, 'input':str(source), 'outputs':[str(destination / name) for name in names]}
    try:
        work.contain_children()
        audio = source
        outputs = []
        if args.operation in ('isolate', 'all'):
            print('Separating vocals...', file=sys.stderr, flush=True)
            normalized = folder / 'input.flac'
            run([tool('ffmpeg'), '-hide_banner','-nostdin','-loglevel','error','-i',str(source),
                 '-map','0:a:0','-vn','-ac','2','-ar','44100','-c:a','flac','-compression_level','5',str(normalized)])
            from .separate import isolate
            model_dir = args.model_dir or Path(settings().get('audio_models', {}).get(args.profile, home() / 'models/audio'))
            audio, result['separation'] = isolate(normalized, folder, args.profile, model_dir, device_preference(args.device))
        if args.operation in ('signals', 'all', *SIGNALS, 'keyframes'):
            operations = (SIGNALS if args.operation in ('signals', 'all') else [args.operation]) + (['keyframes'] if video and args.operation != 'keyframes' else [])
            print('Generating Auto Timing signals...', file=sys.stderr, flush=True)
            outputs += generate(audio if args.operation != 'keyframes' else None, folder, stem, operations, video=video)
        if args.operation in ('isolate', 'all'):
            output = folder / f'{stem} - Vocals.{args.format}'
            if args.format == 'wav':
                run([tool('ffmpeg'),'-hide_banner','-nostdin','-loglevel','error','-i',str(audio),
                     '-map','0:a:0','-c:a','pcm_s24le','-map_metadata','-1',str(output)])
            else:
                run([tool('ffmpeg'),'-hide_banner','-nostdin','-loglevel','error','-i',str(audio),
                     '-map','0:a:0','-vn','-ac','2','-ar','48000','-c:a','libopus','-b:a','192k',
                     '-vbr','on','-compression_level','10','-application','audio','-map_metadata','-1',str(output)])
            outputs.append(output)
        if suffix != '_keyframes.log':
            for index, path in enumerate(outputs):
                if path.name == stem + '_keyframes.log':
                    outputs[index] = path.rename(path.with_name(stem + suffix))
        if sorted(p.name for p in outputs) != sorted(names):
            raise RuntimeError('The generated output set does not match the requested operation.')
        publish(outputs, destination, args.overwrite, folder)
        result['elapsed_seconds'] = round(time.perf_counter()-started, 3)
        return result
    finally:
        for name, previous in environment.items():
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        work.cleanup(folder)
        if parent:
            parent.rmdir()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Auto Timing: vocal separation and signals in Fansub Automatons.')
    parser.add_argument('--version', action='version', version=__version__)
    parser.add_argument('--status', action='store_true')
    parser.add_argument('operation', nargs='?', choices=('isolate','signals','all',*SIGNALS,'keyframes','cleanup-work'))
    parser.add_argument('input', nargs='?', type=Path)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--profile', choices=('quality','fast'), default='quality')
    parser.add_argument('--format', choices=('opus','wav'), default='opus')
    parser.add_argument('--device', choices=('auto','cpu','cuda'))
    parser.add_argument('--video', type=Path)
    parser.add_argument('--model-dir', type=Path)
    parser.add_argument('--work-dir', type=Path)
    parser.add_argument('--overwrite', action='store_true')
    parser.add_argument('--keyframe-suffix', default='_keyframes.log')
    args = parser.parse_args(argv)
    if args.video and args.operation not in ('all', 'signals'):
        parser.error('--video is only used by the all and signals operations.')
    try:
        if args.status:
            with contextlib.redirect_stdout(sys.stderr):
                result = package_status()
        elif not args.operation or not args.input:
            parser.error('An operation and an input file are required.')
        elif args.operation == 'cleanup-work':
            work.cleanup(args.input)
            result = {'cleaned':str(args.input)}
        else:
            with contextlib.redirect_stdout(sys.stderr):
                result = process(args)
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except (OSError, ValueError, RuntimeError, ImportError) as error:
        print(f'Auto Timing: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
