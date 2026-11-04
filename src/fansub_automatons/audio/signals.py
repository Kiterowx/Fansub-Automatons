import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

PRE_FILTER = 'highpass=f=80,lowpass=f=8000,dynaudnorm=f=150:g=5'
OPERATIONS = ('retimes', 'spectral', 'waveform', 'envelope', 'keyframes')


from fansub_automatons.media import tool


def run(command, **kwargs):
    result = subprocess.run(command, stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kwargs)
    if result.returncode:
        error = result.stderr
        if isinstance(error, bytes):
            error = error.decode('utf-8', errors='replace')
        raise RuntimeError(f'{Path(command[0]).name}: {(error or "failed without details").strip()}')
    return result


def keyframes(video, output):
    output = Path(output)
    ffmpeg, scxvid = tool('ffmpeg'), tool('SCXvid')
    command = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error', '-i', str(video),
               '-map', '0:v:0', '-an', '-f', 'yuv4mpegpipe', '-vf',
               'scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2', '-pix_fmt', 'yuv420p',
               '-fps_mode', 'passthrough', '-']


    with tempfile.TemporaryDirectory(prefix='.scxvid-', dir=output.parent) as temporary, tempfile.TemporaryFile() as errors:
        generated = Path(temporary) / 'keyframes.log'
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as decoder:
            try:
                run([scxvid, generated.name], cwd=generated.parent, stdin=decoder.stdout, stdout=subprocess.DEVNULL)
            finally:
                decoder.stdout.close()
                status = decoder.wait()
            if status:
                errors.seek(0)
                raise RuntimeError(errors.read().decode('utf-8', errors='replace').strip())
        if not generated.is_file() or not generated.stat().st_size:
            raise RuntimeError('SCXvid did not produce a keyframe file.')
        generated.replace(output)
    if not output.is_file() or not output.stat().st_size:
        raise RuntimeError('SCXvid did not produce a keyframe file.')


def prepare_audio(audio, output):
    run([tool('ffmpeg'), '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
         '-i', str(audio), '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000',
         '-af', PRE_FILTER, '-c:a', 'pcm_s16le', str(output)], stdout=subprocess.DEVNULL)


def retimes(prepared, folder, stem):
    from .vadflux import export_vadflux

    outputs = []
    for threshold in (30, 40, 50):
        output = folder / f'{stem}_Retimes_{threshold}.txt'
        result = run([tool('ffmpeg'), '-hide_banner', '-nostdin', '-i', str(prepared),
                      '-af', f'silencedetect=n=-{threshold}dB:d=0.03', '-f', 'null', '-'],
                     stdout=subprocess.DEVNULL)
        output.write_bytes(result.stderr)
        outputs.append(output)
    vad = folder / f'{stem}_Retimes_vad.tsv'
    flux = folder / f'{stem}_Retimes_flux.tsv'
    export_vadflux(prepared, vad, flux)
    return outputs + [vad, flux]


def envelope(audio, output):
    result = run([tool('ffmpeg'), '-hide_banner', '-nostdin', '-loglevel', 'error',
                  '-i', str(audio), '-map', '0:a:0', '-vn', '-af',
                  'astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-',
                  '-f', 'null', '-'], stdout=subprocess.PIPE, text=True, encoding='utf-8')
    time = None
    count = 0
    with output.open('w', encoding='utf-8', newline='\n') as target:
        for line in result.stdout.splitlines():
            match = re.search(r'pts_time:([\d.eE+-]+)', line)
            if match:
                time = match.group(1)
            elif line.startswith('lavfi.astats.Overall.RMS_level=') and time is not None:
                target.write(f'{time},{line.split("=", 1)[1]}\n')
                count += 1
    if not count:
        raise RuntimeError('The audio produced no RMS measurements.')


def generate(audio: Path | None, folder: Path, stem: str, operations: list[str],
             video: Path | None = None) -> list[Path]:
    operations = list(dict.fromkeys(operations))
    unknown = set(operations) - set(OPERATIONS)
    if not operations or unknown:
        raise ValueError(f'Choose operations from: {", ".join(OPERATIONS)}.')
    if not stem or stem in ('.', '..') or any(character in stem for character in '/\\:*?"<>|'):
        raise ValueError('The output stem must be a filename without a directory.')
    if any(operation != 'keyframes' for operation in operations):
        if audio is None or not Path(audio).is_file():
            raise ValueError('An existing audio input is required for audio signals.')
    if 'keyframes' in operations and (video is None or not Path(video).is_file()):
        raise ValueError('An existing video input is required for keyframes.')
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    outputs = []
    with tempfile.TemporaryDirectory(prefix='.chrono-signals-', dir=folder) as temporary:
        if 'retimes' in operations or 'spectral' in operations:
            prepared = Path(temporary) / 'prepared.wav'
            prepare_audio(audio, prepared)
            if 'retimes' in operations:
                outputs.extend(retimes(prepared, folder, stem))
            if 'spectral' in operations:
                from .spectral import compute_features, read_wav, write_tsv

                output = folder / f'{stem}_Retimes_spectrum.tsv'
                sample_rate, samples = read_wav(prepared)
                write_tsv(output, compute_features(samples, sample_rate, 32.0, 10.0))
                outputs.append(output)
        if 'waveform' in operations:
            from .waveform import export_waveform

            output = folder / f'{stem}.waveform.json'
            export_waveform(audio, output, 0, tool('ffmpeg'))
            outputs.append(output)
        if 'envelope' in operations:
            output = folder / f'{stem}_envelope.tsv'
            envelope(audio, output)
            outputs.append(output)
        if 'keyframes' in operations:
            output = folder / f'{stem}_keyframes.log'
            keyframes(video, output)
            outputs.append(output)
    return outputs
