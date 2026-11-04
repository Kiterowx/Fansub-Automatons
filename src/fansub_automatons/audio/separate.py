import logging
from pathlib import Path
import time

MODELS = {'quality': 'model_bs_roformer_ep_317_sdr_12.9755.ckpt',
          'fast': 'UVR-MDX-NET-Inst_HQ_5.onnx'}


def isolate(audio, folder, profile, model_dir, device):
    import torch
    import soundfile as sf
    from audio_separator.separator import Separator
    from fansub_automatons.runtime import torch_device, onnx_providers
    active = torch_device(device)
    providers = onnx_providers(device) if profile == 'fast' else ['CPUExecutionProvider']
    if profile == 'fast' and active == 'cuda' and 'CUDAExecutionProvider' not in providers:
        raise RuntimeError('MDX-Net requires ONNX Runtime CUDA for the selected device.')
    chunk_dir = folder / 'separation'
    chunk_dir.mkdir()
    separator = Separator(log_level=logging.WARNING, model_file_dir=str(model_dir),
                          output_dir=str(chunk_dir), output_format='WAV', output_single_stem='Vocals',
                          sample_rate=44100, use_soundfile=True, use_native_fp16=active == 'cuda' and profile == 'quality',
                          mdx_params={'hop_length':1024, 'segment_size':256, 'overlap':0.25, 'batch_size':1, 'enable_denoise':False},
                          mdxc_params={'segment_size':256, 'override_model_segment_size':True, 'overlap':4, 'batch_size':1})
    separator.torch_device = torch.device(active)
    separator.onnx_execution_provider = providers
    loaded = time.perf_counter()
    separator.load_model(model_filename=MODELS[profile])
    inference = time.perf_counter()
    result = folder / 'vocals.flac'
    with sf.SoundFile(audio) as source, sf.SoundFile(result, 'w', samplerate=44100, channels=2, subtype='PCM_24') as target:
        audio_seconds = source.frames / source.samplerate
        while source.tell() < source.frames:
            samples = source.read(600 * source.samplerate, dtype='float32', always_2d=True)
            chunk = chunk_dir / 'input.flac'
            sf.write(chunk, samples, source.samplerate, subtype='PCM_24')
            frames = len(samples)
            del samples
            outputs = separator.separate(str(chunk), custom_output_names={'Vocals':'vocals'})
            separated = chunk_dir / 'vocals.wav'
            if len(outputs) != 1 or not separated.is_file():
                raise RuntimeError('The separator did not produce the requested vocals WAV.')
            with sf.SoundFile(separated) as vocals:
                if vocals.frames != frames or vocals.samplerate != source.samplerate or vocals.channels != 2:
                    raise RuntimeError('Separated vocals do not preserve the input timeline.')
                for block in vocals.blocks(blocksize=65536, dtype='float32', always_2d=True):
                    target.write(block)
            chunk.unlink()
            separated.unlink()
    return result, {'profile':profile, 'model':MODELS[profile], 'device':active, 'audio_seconds':audio_seconds,
                    'load_seconds':inference-loaded,
                    'inference_seconds':time.perf_counter()-inference}
