"""Media executables owned by the shared Fansub Automatons installation."""
import os
from pathlib import Path
import shutil
import subprocess

from .runtime import home, settings

TOOLS = ('ffmpeg', 'ffprobe', 'scxvid')


def tool(name):
    name = name.lower()
    if name not in TOOLS:
        raise ValueError(f'Unknown media tool: {name}')
    configured = settings().get('tools', {}).get(name)
    candidates = [os.environ.get(name.upper()), configured, home() / 'tools' / 'bin' / f'{name}.exe']
    for value in candidates:
        if value and Path(value).is_file():
            return str(Path(value).resolve())

    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(f'{name} is missing. Open Hephaestus Fansubber / Install / Media tools.')


def environment():
    result = os.environ.copy()
    directories = list(dict.fromkeys(str(Path(tool(name)).parent) for name in ('ffmpeg', 'ffprobe')))
    result['PATH'] = os.pathsep.join([*directories, result.get('PATH', '')])
    result['FFMPEG_BINARY'] = result['FFMPEG'] = tool('ffmpeg')
    result['FFPROBE'] = tool('ffprobe')
    return result


def status():
    result = {}
    for name in TOOLS:
        try:
            path = tool(name)
            args = [path] if name == 'scxvid' else [path, '-version']
            checked = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                                     timeout=15, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            output = (checked.stdout + checked.stderr).decode('utf-8', errors='replace')
            result[name] = {'path': path, 'ready': checked.returncode == 0, 'version': output.splitlines()[0] if output else ''}
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result[name] = {'ready': False, 'error': str(error)}
    return result
