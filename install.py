"""Fansub Automatons installer. Executed by the private, verified Python bootstrap."""
import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import venv

from installer_deploy import activate, atomic_write, encoded, recover_pending
from installer_tools import install_tools

VERSION = "1.2.0"
ROOT = Path(__file__).resolve().parent
MODULES = ("png2ass", "automask", "automotion", "chrono_audio")
CHOICES = (*MODULES,"autoblur","all")


def run(arguments, environment, capture=False):
    with subprocess.Popen([str(value) for value in arguments], env=environment,
                          text=True, encoding="utf-8", errors="replace",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)) as process:
        lines = []
        for line in process.stdout:
            lines.append(line)
            if not capture:
                print(line, end='', flush=True)
        if process.wait():
            raise RuntimeError('Command failed: ' + str(arguments[0]) + '\n' + ''.join(lines[-30:]))
        return ''.join(lines) if capture else ''


def compute_profile(requested):
    if requested != "auto":
        return requested
    program = shutil.which("nvidia-smi")
    if program:
        try:
            result = subprocess.run([program, "--query-gpu=driver_version", "--format=csv,noheader"],
                                    capture_output=True, text=True, timeout=10, check=True)
            if int(result.stdout.split(".")[0]) >= 560:
                return "cuda"
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return "cpu"


@contextlib.contextmanager
def exclusive_install(root):
    root.mkdir(parents=True, exist_ok=True)
    path = root / "install.lock"
    with path.open("a+b") as stream:
        stream.seek(0)
        stream.write(b"0")
        stream.truncate(1)
        stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)



def child_guard():
    source = ROOT / 'src/fansub_automatons/audio/work.py'
    spec = importlib.util.spec_from_file_location('_fansub_install_job',source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.contain_children()
    return module


@contextlib.contextmanager
def staged_runtime(root):
    parent = (root / 'runtimes').resolve()
    candidate = parent / ('v' + VERSION + '-' + uuid.uuid4().hex[:8])
    try:
        yield candidate
    except BaseException:
        manifest = root / 'olympus.json'
        try:
            active = json.loads(manifest.read_text(encoding='utf-8')).get('python','') if manifest.exists() else ''
        except (OSError, ValueError):
            active = str(candidate)
        in_use = bool(active) and Path(active).resolve().is_relative_to(candidate)
        if not in_use and candidate.exists() and candidate.resolve().parent == parent:
            shutil.rmtree(candidate, ignore_errors=True)
        raise


def ensure_space(path, extra=0):
    available = shutil.disk_usage(path).free
    required = 2 * 1024**3 + extra
    if available < required:
        raise RuntimeError(f'Not enough free space: {available / 1024**3:.1f} GiB available; {required / 1024**3:.1f} GiB required, including a 2 GiB reserve. No runtime has been replaced.')


def source_digest():
    digest = hashlib.sha256()
    for path in [ROOT/'pyproject.toml', *sorted((ROOT/'src').rglob('*.py'))]:
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Hephaestus Fansubber — install Fansub Automatons.')
    parser.add_argument('--modules',nargs='+',choices=CHOICES,default=['all'])
    parser.add_argument('--compute',choices=('auto','cpu','cuda'),default='auto')
    parser.add_argument('--home',type=Path)
    parser.add_argument('--aegisub',type=Path)
    parser.add_argument('--models',action='store_true',help='Download the Auto Mask models during installation.')
    parser.add_argument('--deploy-only',action='store_true')
    parser.add_argument('--tools-only',action='store_true')
    args = parser.parse_args(argv)
    if platform.system()!='Windows' or platform.machine().lower() not in ('amd64','x86_64'):
        parser.error('This release requires Windows x64.')
    if not (3,11)<=sys.version_info[:2]<(3,14) or sys.maxsize<=2**32:
        parser.error('Use Install.cmd to prepare the supported private Python.')
    root = (args.home or Path(os.environ['LOCALAPPDATA'])/'Kiterow/Fansub Automatons').expanduser().resolve()
    aegisub = (args.aegisub or Path(os.environ['APPDATA'])/'Aegisub').expanduser().resolve()
    if root==root.parent or len(root.parts)<3:
        parser.error('Choose a dedicated installation folder.')
    requested = set((*MODULES,'autoblur') if 'all' in args.modules else args.modules)
    guard = child_guard()
    with exclusive_install(root), staged_runtime(root) as candidate:
        recover_pending(root,aegisub)
        manifest_path = root/'olympus.json'
        old = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.is_file() else {}
        previous = set(old.get('modules',[]))
        if not previous.issubset(CHOICES):
            parser.error('The installed automaton list is invalid.')
        selected = previous | requested
        backends = set(MODULES) if selected.intersection(MODULES) else set()
        selected.update(backends)
        python = Path(old.get('python',root/'runtime/Scripts/python.exe'))
        tools = old.get('tools',{})
        profile = compute_profile(args.compute)
        unchanged = old.get('healthy') and old.get('source_digest') == source_digest() and old.get('compute') == profile and python.is_file()
        if not args.deploy_only and not args.tools_only and backends and not unchanged:
            ensure_space(root, (12 if profile == 'cuda' else 4) * 1024**3)
        else:
            ensure_space(root, 512 * 1024**2)
        if args.tools_only or selected.intersection(('automask','chrono_audio')):
            print('Verifying FFmpeg, FFprobe and SCXvid...',flush=True)
            tools = install_tools(ROOT,root)
        if args.tools_only:
            pending = {**old,'version':1,'tools':tools,'source':str(ROOT),'device':old.get('device',args.compute)}
            if not old:
                pending.update(healthy=False,modules=[])
            atomic_write(manifest_path,encoded(pending))
            print(json.dumps({'tools':tools},ensure_ascii=False))
            return 0
        environment = os.environ.copy()
        environment.update(PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1',PIP_NO_CACHE_DIR='1',
                           PIP_DISABLE_PIP_VERSION_CHECK='1',CUDA_CACHE_DISABLE='1',PYTORCH_JIT='0',
                           KITE_OLYMPUS_HOME=str(root),FANSUB_AUTOMATONS_HOME=str(root),KITE_OLYMPUS_DEVICE=args.compute)
        for name,path in tools.items():
            environment[name.upper()] = path
        if tools:
            environment['PATH'] = os.pathsep.join([*dict.fromkeys(str(Path(p).parent) for p in tools.values()),environment.get('PATH','')])
        profile = compute_profile(args.compute)
        if args.deploy_only:
            if backends and (not python.is_file() or not old.get('healthy')):
                parser.error('A verified runtime is required for --deploy-only.')
        elif backends and not unchanged and requested != {'autoblur'}:
            print('Preparing a new runtime; the current installation remains available.',flush=True)
            venv.EnvBuilder(with_pip=True).create(candidate)
            python = candidate/'Scripts/python.exe'
            run([python,'-B',ROOT/'installer_reuse.py','--release',ROOT,'--modules',*sorted(backends),
                 '--profile',profile,'--previous-python',old.get('python','')],environment)
            run([python,'-B','-m','pip','install','--no-cache-dir','--no-compile','setuptools>=68','wheel'],environment)
            with tempfile.TemporaryDirectory(prefix='packages-',dir=root) as temporary:
                stage = Path(temporary)
                shutil.copytree(ROOT/'src',stage/'src',ignore=shutil.ignore_patterns('__pycache__','*.pyc','*.egg-info'))
                shutil.copy2(ROOT/'pyproject.toml',stage/'pyproject.toml')
                shutil.copy2(ROOT/'LICENSE',stage/'LICENSE')
                packages = [str(stage)]
                if backends.intersection(('automotion','chrono_audio')) or profile=='cuda' and 'automask' in backends:
                    variant = 'cu126' if profile=='cuda' else 'cpu'
                    run([python,'-B','-m','pip','install','--no-cache-dir','--no-compile',
                         'torch==2.10.0+'+variant,'--index-url','https://download.pytorch.org/whl/'+variant],environment)
                if backends.intersection(('automask','chrono_audio')):
                    packages.append('onnxruntime-gpu==1.24.4' if profile=='cuda' else 'onnxruntime==1.24.2')
                run([python,'-B','-m','pip','install','--no-cache-dir','--no-compile','--no-build-isolation',*packages],environment)
            run([python,'-B','-m','pip','check'],environment)
            print('Checking every installed backend...',flush=True)
            result = json.loads(run([python,'-B','-m','fansub_automatons','status'],environment,capture=True))
            failures = {name:result['modules'].get(name) for name in backends if not result['modules'].get(name,{}).get('ready')}
            if failures:
                raise RuntimeError(json.dumps(failures,ensure_ascii=False))
        if unchanged and not args.deploy_only:
            run([python,'-B','-m','pip','check'],environment)
            result = json.loads(run([python,'-B','-m','fansub_automatons','status'],environment,capture=True))
            if not all(result['modules'].get(name,{}).get('ready') for name in backends):
                raise RuntimeError('The shared runtime needs repair. Its files have been preserved.')
        if args.models or ('automask' in requested and not args.deploy_only):
            if 'automask' not in selected:
                parser.error('--models requires Auto Mask.')
            run([python,'-B','-m','fansub_automatons.mask','--install-models'],environment)
        pending = {**old,'version':1,'release':VERSION,'healthy':True,'modules':sorted(selected),
                   'compute':profile,'device':args.compute,'source':str(ROOT),'tools':tools,'source_digest':source_digest()}
        if backends:
            pending['python'] = str(python)
        print('Activating verified scripts and configuration...',flush=True)
        backup = activate(ROOT,root,aegisub,selected,pending)
        print(json.dumps({'installed':sorted(selected),'python':pending.get('python'),'home':str(root),
                          'backup':str(backup)},ensure_ascii=False))
    return 0


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as error:
        print(f'Hephaestus Fansubber: {error}',file=sys.stderr)
        raise SystemExit(1)
