from pathlib import Path


def run_vad(audio, sr, model, get_speech_timestamps):
    import torch

    speeches = get_speech_timestamps(
        torch.FloatTensor(audio), model, sampling_rate=sr, threshold=0.4,
        min_speech_duration_ms=80, min_silence_duration_ms=30,
    )
    return [(round(segment['start'] / sr * 1000, 1),
             round(segment['end'] / sr * 1000, 1)) for segment in speeches]


def run_flux(audio, sr):
    import librosa

    hop_length = int(sr * 0.01)
    onset_env = librosa.onset.onset_strength(y=audio, sr=sr, hop_length=hop_length)
    max_val = onset_env.max()
    if max_val > 0:
        onset_env = onset_env / max_val
    frames = librosa.onset.onset_detect(
        onset_envelope=onset_env, sr=sr, hop_length=hop_length,
        backtrack=False, units='frames', delta=0.3,
    )
    return [(round(frame * hop_length / sr * 1000, 1), 'onset', float(onset_env[frame]))
            for frame in frames]


def export_vadflux(prepared: Path, vad: Path, flux: Path):
    import soundfile as sf
    import torch

    previous_threads = torch.get_num_threads()
    try:
        from silero_vad import get_speech_timestamps, load_silero_vad

        audio, sr = sf.read(prepared, dtype='float32', always_2d=False)
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        if sr != 16000 or audio.size == 0:
            raise ValueError('VADFlux requires nonempty 16 kHz audio.')
        torch.set_num_threads(1)
        segments = run_vad(audio, sr, load_silero_vad(onnx=True), get_speech_timestamps)
        with vad.open('w', encoding='utf-8', newline='') as out:
            out.write('start_ms\tend_ms\r\n')
            for start, end in segments:
                out.write(f'{start}\t{end}\r\n')
        events = run_flux(audio, sr)
        with flux.open('w', encoding='utf-8', newline='') as out:
            out.write('time_ms\ttype\tscore\r\n')
            for time_ms, event_type, score in events:
                out.write(f'{time_ms}\t{event_type}\t{score}\r\n')
    finally:
        torch.set_num_threads(previous_threads)


def main():
    import argparse

    parser = argparse.ArgumentParser(description='Chrono Audio VAD and flux')
    parser.add_argument('input', type=Path)
    parser.add_argument('--vad', type=Path, required=True)
    parser.add_argument('--flux', type=Path, required=True)
    args = parser.parse_args()
    export_vadflux(args.input, args.vad, args.flux)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
