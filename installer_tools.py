import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile


def verified_asset(release, name, root):
    manifest = json.loads((release / 'assets.json').read_text(encoding='utf-8'))
    item = manifest[name]
    path = (release / 'assets' / item['file']).resolve()
    if not path.is_relative_to((release / 'assets').resolve()):
        raise ValueError('Asset path escapes the release.')
    if not path.is_file():
        cache = root / 'downloads'
        cache.mkdir(parents=True, exist_ok=True)
        path = cache / (item['sha256'][:12] + '-' + Path(item['file']).name)
        if not path.is_file():
            request = urllib.request.Request(item['url'], headers={'User-Agent': 'Fansub-Automatons'})
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=cache, suffix='.part', delete=False) as output:
                    temporary = Path(output.name)
                    with urllib.request.urlopen(request, timeout=120) as response:
                        shutil.copyfileobj(response, output, 1024 * 1024)
                with temporary.open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest().lower() != item['sha256'].lower():
                        raise ValueError(f'The {name} download failed SHA-256 verification.')
                temporary.replace(path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    with path.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual.lower() != item['sha256'].lower():
        raise ValueError(f'The {name} package failed SHA-256 verification. Download the release again.')
    return path, actual


def extract_zip(archive, destination):
    destination = destination.resolve()
    with zipfile.ZipFile(archive) as source:
        for item in source.infolist():
            path = (destination / item.filename).resolve()
            if not path.is_relative_to(destination) or item.external_attr >> 16 & 0o170000 == 0o120000:
                raise ValueError('Unsafe archive member.')
        source.extractall(destination)


def run_tool(arguments, **kwargs):
    return subprocess.run([str(v) for v in arguments], check=True, timeout=30,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), **kwargs)


def install_tools(release, root):
    archive, ffmpeg_hash = verified_asset(release, 'ffmpeg', root)
    metadata = json.loads((release / 'assets.json').read_text(encoding='utf-8'))['scxvid']
    scxvid_hash = metadata['sha256']
    folder = root / 'tools' / (ffmpeg_hash[:12] + '-' + scxvid_hash[:12])
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        for name in ('ffmpeg.exe','ffprobe.exe','LICENSE'):
            matches = [item for item in names if item.endswith('/'+name)]
            if len(matches) != 1:
                raise ValueError('Missing or ambiguous media tool: '+name)
            source = matches[0]
            target = folder/name
            with bundle.open(source) as stream:
                expected = hashlib.file_digest(stream,'sha256').hexdigest()
            actual = None
            if target.is_file():
                with target.open('rb') as stream:
                    actual = hashlib.file_digest(stream,'sha256').hexdigest()
            if actual != expected:
                if shutil.disk_usage(folder).free < bundle.getinfo(source).file_size + 2*1024**3:
                    raise RuntimeError('Not enough free space for media tools and the 2 GiB reserve.')
                temporary = target.with_suffix('.part')
                try:
                    with bundle.open(source) as stream, temporary.open('wb') as output:
                        shutil.copyfileobj(stream,output,1024*1024)
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)
        target = folder/'scxvid.exe'
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != scxvid_hash:
            bundled = release/'assets'/metadata['file']
            if bundled.is_file():
                scxvid, _ = verified_asset(release,'scxvid',root)
                shutil.copyfile(scxvid,target)
            else:
                if shutil.disk_usage(folder).free < 2*1024**3 + 2*1024**2:
                    raise RuntimeError('Not enough free space for SCXvid and the 2 GiB reserve.')
                with tempfile.TemporaryDirectory(prefix='scxvid-',dir=folder) as temporary:
                    temporary = Path(temporary)
                    package = temporary/'scxvid.7z'
                    request = urllib.request.Request(metadata['source'],headers={'User-Agent':'Hephaestus-Fansubber'})
                    with urllib.request.urlopen(request,timeout=60) as response:
                        data = response.read(2*1024**2)
                    if hashlib.sha256(data).hexdigest() != metadata['archive_sha256']:
                        raise ValueError('The upstream SCXvid archive failed SHA-256 verification.')
                    package.write_bytes(data)
                    run_tool(['tar.exe','-xf',package,'-C',temporary,'scxvid.exe'],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                    executable = temporary/'scxvid.exe'
                    if hashlib.sha256(executable.read_bytes()).hexdigest() != scxvid_hash:
                        raise ValueError('The upstream SCXvid executable failed SHA-256 verification.')
                    executable.replace(target)
    paths = {name: str(folder / f'{name}.exe') for name in ('ffmpeg', 'ffprobe', 'scxvid')}
    for name in ('ffmpeg', 'ffprobe'):
        run_tool([paths[name], '-version'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    with tempfile.TemporaryDirectory(prefix='probe-', dir=folder) as temporary:
        output = Path(temporary) / 'keyframes.log'
        stream = run_tool([paths['ffmpeg'],'-hide_banner','-nostdin','-loglevel','error','-f','lavfi',
                           '-i','color=black:s=64x64:r=24','-frames:v','4','-pix_fmt','yuv420p','-f','yuv4mpegpipe','-'],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        run_tool([paths['scxvid'],output.name], cwd=output.parent, input=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        rows = [line for line in output.read_text().splitlines() if line and not line.startswith('#')]
        if len(rows) != 4 or not rows[0].startswith('i '):
            raise RuntimeError('SCXvid did not return four frames with an initial keyframe.')
    return paths
