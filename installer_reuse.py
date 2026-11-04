"""Reuse verified compatible Python packages without changing their installation."""
import argparse
import base64
import csv
import hashlib
import importlib.metadata as metadata
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import sysconfig
import tomllib

from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.utils import canonicalize_name
from pip._vendor.distlib.scripts import ScriptMaker


def source_paths(previous=''):
    candidates = [previous, shutil.which('python'),
                  str(Path(os.environ['LOCALAPPDATA']) / 'Programs/Python' /
                      ('Python' + ''.join(map(str,sys.version_info[:2]))) / 'python.exe')]
    launcher = shutil.which('py')
    if launcher:
        try:
            output = subprocess.run([launcher,'-0p'],capture_output=True,text=True,timeout=10,
                                    creationflags=subprocess.CREATE_NO_WINDOW).stdout
            candidates += re.findall(r'[A-Za-z]:\\[^\r\n]+',output)
        except (OSError,subprocess.SubprocessError):
            pass
    probe = 'import json,sys,struct,sysconfig; print(json.dumps([list(sys.version_info[:2]),struct.calcsize("P"),sysconfig.get_config_var("SOABI"),sys.path]))'
    paths, visited = [], set()
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file() or str(Path(candidate).resolve()).lower() in visited:
            continue
        visited.add(str(Path(candidate).resolve()).lower())
        try:
            result = subprocess.run([candidate,'-I','-B','-c',probe],capture_output=True,text=True,
                                    timeout=15,check=True,creationflags=subprocess.CREATE_NO_WINDOW)
            version,bits,abi,roots = json.loads(result.stdout)
            if version != list(sys.version_info[:2]) or bits != struct.calcsize('P') or abi!=sysconfig.get_config_var('SOABI'):
                continue
            for root in roots:
                path = Path(root).resolve()
                if path.name.lower()=='site-packages' and path.is_dir() and str(path) not in paths:
                    paths.append(str(path))
        except (OSError,ValueError,subprocess.SubprocessError):
            continue
    return paths


def requirements(release, modules, profile):
    project = tomllib.loads((release/'pyproject.toml').read_text(encoding='utf-8'))['project']
    projects = {canonicalize_name(project['name']): project}
    pending = ['setuptools>=68','wheel',*project.get('dependencies',[])]
    if set(modules).intersection(('automotion','chrono_audio')) or profile=='cuda' and 'automask' in modules:
        pending.append('torch==2.10.0+' + ('cu126' if profile=='cuda' else 'cpu'))
    if set(modules).intersection(('automask','chrono_audio')):
        pending.append('onnxruntime-gpu==1.24.4' if profile=='cuda' else 'onnxruntime==1.24.2')
    external, seen = [], set()
    while pending:
        value = pending.pop(0)
        if value in seen:
            continue
        seen.add(value)
        requirement = Requirement(value)
        project = projects.get(canonicalize_name(requirement.name))
        if project:
            for extra in requirement.extras:
                pending.extend(project.get('optional-dependencies',{}).get(extra,[]))
        else:
            external.append(requirement)
    return external


def compatible_packages(paths, roots):
    available = {}
    for dist in metadata.distributions(path=paths):
        available.setdefault(canonicalize_name(dist.metadata['Name']),[]).append(dist)
    constraints, selected, expanded = {}, {}, set()
    pending = list(roots)
    while pending:
        req = pending.pop(0)
        if req.marker and not req.marker.evaluate({'extra':''}):
            continue
        name = canonicalize_name(req.name)
        constraints.setdefault(name,[]).append(req)
        options = [dist for dist in available.get(name,[]) if all(not r.url and dist.version in r.specifier for r in constraints[name])]
        if not options:
            selected.pop(name,None)
            continue
        dist = selected[name] = options[0]
        key = (name,dist.version,tuple(sorted(req.extras)))
        if key in expanded:
            continue
        expanded.add(key)
        for value in dist.requires or []:
            dep = Requirement(value)
            if not dep.marker or any(dep.marker.evaluate({'extra':extra}) for extra in {'',*req.extras}):
                dep.marker = None
                pending.append(dep)
    return selected


def verified_files(dist, target):
    site = Path(dist.locate_file('')).resolve()

    rows = list(csv.reader(io.StringIO(dist.read_text('RECORD') or '')))
    records = [Path(row[0]) for row in rows if row[0].endswith('.dist-info/RECORD')]
    if len(records)!=1 or not (target/records[0]).resolve().is_relative_to(target.resolve()):
        raise ValueError('package has no wheel RECORD')
    direct = dist.read_text('direct_url.json')
    if direct and json.loads(direct).get('dir_info',{}).get('editable'):
        raise ValueError('editable package')
    entry_names = {entry.name for entry in dist.entry_points if entry.group in ('console_scripts','gui_scripts')}
    files = []
    for filename,digest,expected_size in rows:
        file = Path(filename)
        if file.suffix=='.pyc' or file==records[0]:
            continue
        source = Path(dist.locate_file(file)).resolve()
        if not source.is_relative_to(site):
            if source.parent==site.parent.parent/'Scripts' and source.stem in entry_names:
                continue
            raise ValueError('package contains external data files')
        destination = target/source.relative_to(site)
        if destination.exists():
            raise ValueError('package overlaps an existing runtime file')
        if '=' not in digest or not source.is_file():
            raise ValueError('package file is missing or unverifiable')
        algorithm, expected_hash = digest.split('=',1)
        with source.open('rb') as stream:
            value = hashlib.file_digest(stream,algorithm).digest()
        actual = base64.urlsafe_b64encode(value).rstrip(b'=').decode()
        if actual != expected_hash or expected_size and source.stat().st_size!=int(expected_size):
            raise ValueError('installed package file differs from its RECORD: ' + str(file))
        files.append((source,destination,algorithm+'='+actual,source.stat().st_size))
    return files, target/str(records[0])


def reuse_package(dist, target, scripts, verified=None):
    files, record = verified or verified_files(dist,target)
    rows, linked, copied = [], 0, 0
    for source,destination,digest,size in files:
        destination.parent.mkdir(parents=True,exist_ok=True)


        try:
            if source.suffix.lower() not in ('.dll','.pyd','.lib'):
                raise OSError('copy metadata and source files')
            os.link(source,destination)
            linked += size
        except OSError:
            shutil.copy2(source,destination)
            copied += size
        rows.append((destination.relative_to(target).as_posix(),digest,size))
    maker = ScriptMaker(None,str(scripts))
    maker.executable = sys.executable
    maker.variants = {''}
    for entry in dist.entry_points:
        if entry.group not in ('console_scripts','gui_scripts'):
            continue
        for filename in maker.make(entry.name+' = '+entry.value,options={'gui':entry.group=='gui_scripts'}):
            path = Path(filename)
            digest = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b'=').decode()
            rows.append((Path(os.path.relpath(path,target)).as_posix(),'sha256='+digest,path.stat().st_size))
    rows.append((record.relative_to(target).as_posix(),'',''))
    with record.open('w',encoding='utf-8',newline='') as stream:
        csv.writer(stream).writerows(rows)
    return {'name':dist.metadata['Name'],'version':dist.version,'source':str(dist.locate_file('')),
            'linked_bytes':linked,'copied_bytes':copied}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--release',type=Path,required=True)
    parser.add_argument('--modules',nargs='+',required=True)
    parser.add_argument('--profile',required=True)
    parser.add_argument('--previous-python',default='')
    args = parser.parse_args()
    paths = source_paths(args.previous_python)
    selected = compatible_packages(paths,requirements(args.release,args.modules,args.profile))
    target, scripts = Path(sysconfig.get_path('purelib')), Path(sysconfig.get_path('scripts'))
    report = []
    for name,dist in sorted(selected.items()):
        try:
            current = metadata.distribution(name)
            if Path(current.locate_file('')).resolve()==target.resolve() and current.read_text('METADATA') and current.read_text('RECORD'):
                if all(Path(current.locate_file(file)).is_file() for file in current.files or [] if file.suffix != '.pyc'):
                    continue
        except metadata.PackageNotFoundError:
            pass
        print('Checking installed requirement: '+name+' '+dist.version,flush=True)
        try:
            files,record = verified_files(dist,target)
        except (OSError,ValueError) as error:
            print('Install from package source instead: '+name+' ('+str(error)+')',flush=True)
            continue

        report.append(reuse_package(dist,target,scripts,(files,record)))
        print('Reused: '+name+' '+dist.version,flush=True)
    (Path(sys.prefix)/'reused-packages.json').write_text(json.dumps(report,indent=2),encoding='utf-8')


if __name__=='__main__':
    main()
