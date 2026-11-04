import importlib.util
from .runtime import settings
from .media import tool

MODULES = {'png2ass': 'fansub_automatons.drawing', 'automask': 'fansub_automatons.mask',
           'automotion': 'fansub_automatons.motion', 'chrono_audio': 'fansub_automatons.audio'}


def preflight(name, capability='default'):
    if name not in MODULES:
        return {'ready': False, 'error': 'Unknown automaton.'}
    try:
        config = settings()
        if config.get('healthy') is False:
            raise RuntimeError('The last installation was not verified. Run Install to repair it.')
        if importlib.util.find_spec(MODULES[name]) is None:
            raise ImportError(f'The {name} backend is not installed.')
        required = []
        if name == 'automask':
            required = ['ffmpeg']
        if name == 'chrono_audio':
            required = ['ffmpeg', 'ffprobe']
            if capability in ('default', 'all', 'keyframes'):
                required.append('scxvid')
        for executable in required:
            tool(executable)
        return {'ready': True}
    except (OSError, ImportError, RuntimeError, ValueError) as error:
        return {'ready': False, 'error': str(error)}
