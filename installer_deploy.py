import json
import hashlib
import os
from pathlib import Path
import time
import uuid


def replace(source, target):
    for attempt in range(15):
        try:
            os.replace(source, target)
            return
        except PermissionError as error:
            if getattr(error, 'winerror', None) not in (5, 32, 33) or attempt == 14:
                raise
            time.sleep(0.1)


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.new')
    try:
        with temporary.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def backup_root(root):
    documents = Path.home() / 'Documents'
    if os.name == 'nt':
        import ctypes
        value = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, value) == 0:
            documents = Path(value.value)
    identity = hashlib.sha256(str(root.resolve()).casefold().encode()).hexdigest()[:12]
    return documents / 'Aegisub Maintenance' / 'Fansub Automatons' / identity


def deployment_files(release, aegisub, selected):
    source = release / 'integrations/aegisub'
    modules = ['Core.lua','UI.lua','PyBridge.lua','AssContext.lua','ShapeOptimizer.lua',
               'Automatons.lua','MotionEngine.lua','Timing.lua','EventOps.lua']
    macros = ['kite.Hephaestus.lua']
    if (aegisub / 'automation/autoload/kite.ChronoSuite.lua').is_file():
        macros.append('kite.ChronoSuite.lua')
    files = {}
    vendor = json.loads((release / 'vendor/lua.json').read_text(encoding='utf-8'))
    dependencies = set(vendor['groups']['common'])
    for name in ('autoblur','png2ass','automask','automotion','chrono_audio'):
        dependencies.update(vendor['groups'].get(name, []))
    for name in sorted(dependencies):
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Invalid Lua dependency path.')
        data = (release / 'vendor/lua' / relative).read_bytes()
        if hashlib.sha256(data).hexdigest() != vendor['files'][name]:
            raise ValueError(f'Lua dependency checksum mismatch: {name}')
        target = aegisub / 'automation/include' / relative
        if not target.is_file():
            files[target] = data
    if 'tstools/Yutils.lua' in dependencies:
        files[aegisub / 'automation/include/Yutils.lua'] = b'return require("tstools.Yutils")\n'
    for name in modules:
        files[aegisub / 'automation/include/kite' / name] = (source / 'include/kite' / name).read_bytes()
    for name in macros:
        files[aegisub / 'automation/autoload' / name] = (source / 'autoload' / name).read_bytes()
    for name in ('kite.AutoBlur.lua','kite.AutoDrawing.lua','kite.AutoMask.moon','kite.AutoMotion.lua',
                 'kite.AutoTiming.lua','kite.PNG2ASS.lua','kite.ChronoAudio.lua','kite.Wave2json.moon'):
        path = aegisub / 'automation/autoload' / name
        if path.is_file():
            files[path] = None
    for name in ('LineOps.lua','Settings.lua','Media.lua','Color.lua','AssDrawing.lua','AutoTiming.lua', 'AutomatonLoader.lua', 'ChronoLocale.lua', 'Waveform.lua', 'TimingAudio.lua', 'TimingWaveform.lua', 'Olympus.lua'):
        path = aegisub / 'automation/include/kite' / name
        if path.is_file():
            files[path] = None
    return files


def hotkey_mappings():
    root = 'Hephaestus Fansubber/Automatons/'
    result = {}
    groups = {
        ('kite.PNG2ASS','kite.AutoDrawing'): {'PNG2ASS/PNG2ASS':'Auto Drawing/Convert','PNG2ASS':'Auto Drawing/Convert'},
        ('kite.ChronoAudio','kite.AutoTiming'): {f'Chrono Audio/{name}':f'Auto Timing/{new}' for name,new in
            [('Isolator','Audio/Isolator'),('Signals','Audio/Signals'),('Complete','Audio/Complete'),('Keyframes','Keyframes')]},
        ('kite.Wave2json','kite.AutoTiming'): {f'Wave2json/{name}':f'Auto Timing/Waveform/{name}' for name in
            ['Full audio','Selected span','Each selected line']},
        ('kite.ChronoSuite','kite.AutoTiming'): {f'{prefix}{name}':f'Auto Timing/{new}' for prefix in
            ['Chrono Suite/',': Kite Hotkeys :/Chrono Suite/'] for name,new in
            [('Autotiming','Timing'),('Extract KF (SCXvid)','Keyframes'),('Scream Detector','Scream Detector')]},
    }
    for (old_owner,_), paths in groups.items():
        for old,new in paths.items():
            for prefix in ('','Kite/'):
                result[f'automation/lua/{old_owner}/{prefix}{old}'] = f'automation/lua/kite.Hephaestus/{root}{new}'
    for old,new in {'AutoBlur':'Auto Blur', **{'AutoMotion/' + name:'Auto Motion/' + name for name in
                    ('Generar y aplicar','Historial del proyecto','Quitar motion de la selección')},
                    'AutoMask/AutoMask':'Auto Mask/Open','AutoMask/Find surface inside clip':'Auto Mask/Find surface inside clip',
                    'AutoMask/Classic AutoGrask':'Auto Mask/Classic AutoGrask'}.items():
        owner = old.split('/')[0]
        for prefix in ('','Kite/'):
            result[f'automation/lua/kite.{owner}/{prefix}{old}'] = f'automation/lua/kite.Hephaestus/{root}{new}'
    return result


def migrate_command(value, mappings):
    value = mappings.get(value, value)
    for owner in ('AutoBlur','AutoDrawing','AutoMask','AutoMotion','AutoTiming'):
        root = f'automation/lua/kite.{owner}/'
        for prefix in ('','Kite/'):
            if value.startswith(root + prefix + 'Hephaestus Fansubber/Automatons/'):
                return 'automation/lua/kite.Hephaestus/' + value[len(root + prefix):]
    return value


def migrate_commands(value, mappings):
    if isinstance(value, dict):
        result = {}
        for key,item in value.items():
            target = migrate_command(key,mappings)
            updated = migrate_commands(item,mappings)
            if target in result and isinstance(updated,list) and isinstance(result[target],list):
                result[target] += [entry for entry in updated if entry not in result[target]]
            else:
                result[target] = updated
        return result
    if isinstance(value,list):
        return [migrate_commands(item,mappings) for item in value]
    return migrate_command(value,mappings) if isinstance(value,str) else value


def activate(release, root, aegisub, selected, manifest):
    files = deployment_files(release,aegisub,selected) if aegisub else {}
    if aegisub:
        config = {'version':1,'home':str(root),'python':manifest.get('python',''),'source':str(release),'device':manifest['device']}
        files[aegisub / 'config/kite.Automatons.json'] = encoded(config)
        if (aegisub / 'config/kite.Olympus.json').exists():
            files[aegisub / 'config/kite.Olympus.json'] = None
        for name in ('config/kite.PNG2ASS.conf','kite.automask.conf','kite-uvr5.conf'):
            legacy = aegisub / name
            if legacy.is_file():files[legacy] = None
        registry = aegisub / 'config/l0.DependencyControl.json'
        catalog = release / 'integrations/aegisub/DependencyControl.json'
        if registry.is_file() and catalog.is_file():
            current = json.loads(registry.read_text(encoding='utf-8-sig'))
            feed = json.loads(catalog.read_text(encoding='utf-8'))
            for name in ('AutoBlur','AutoDrawing','AutoMask','AutoMotion','AutoTiming','PNG2ASS','ChronoAudio','Wave2json'):
                current.get('macros',{}).pop('kite.'+name,None)
            for name in ('LineOps','Settings','Media','Color','AssDrawing','AutoTiming','AutomatonLoader','ChronoLocale','Waveform','TimingAudio','TimingWaveform','Olympus'):
                current.get('modules',{}).pop('kite.'+name,None)
            if not any((aegisub / 'automation/autoload' / ('kite.MakeupnPosing'+extension)).is_file() for extension in ('.lua','.moon')):
                current.get('macros',{}).pop('kite.MakeupnPosing',None)
            for kind in ('macros','modules'):
                for name,entry in feed[kind].items():
                    record = current.get(kind,{}).get(name)
                    if record is not None:
                        channel = next(iter(entry['channels'].values()))
                        if any(files.get(aegisub / item['localFilePath']) is not None for item in channel['files']):
                            record.update(version=channel['version'],requiredModules=channel.get('requiredModules',[]))
            files[registry] = encoded(current)
        for name in ('hotkey.json','automation.json','config/kite.settings.json','config/kite.settings.json.last-good'):
            path = aegisub / name
            if path.is_file():
                current = json.loads(path.read_text(encoding='utf-8-sig'))
                migrated = migrate_commands(current,hotkey_mappings())
                if name.startswith('config/kite.settings.json'):
                    for namespace in ('kite.AutoMask','kite.PNG2ASS','kite.AutoDrawing'):
                        owner = migrated.get(namespace,{})
                        package = owner.get('package')
                        if isinstance(package,dict):
                            package.pop('install_source',None)
                            package.pop('python',None)
                            if not package:owner.pop('package',None)
                if migrated != current:
                    files[path] = encoded(migrated)
    files[root / 'olympus.json'] = encoded(manifest)
    backup = backup_root(root) / (time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
    backup.mkdir(parents=True)
    journal, originals, applied = [], {}, []
    for index,(target,data) in enumerate(files.items()):
        previous = target.read_bytes() if target.is_file() else None
        if previous == data:
            continue
        originals[target] = previous
        copy = backup / str(index)
        if previous is not None:
            copy.write_bytes(previous)
        journal.append({'target':str(target),'backup':str(copy) if previous is not None else None})
    atomic_write(backup / 'restore.json',encoded(journal))
    try:
        for target,previous in originals.items():
            data = files[target]
            applied.append(target)
            if data is None:
                target.unlink()
            else:
                atomic_write(target,data)
    except BaseException:
        failures = []
        for target in reversed(applied):
            try:
                previous = originals[target]
                if previous is None:
                    target.unlink(missing_ok=True)
                else:
                    atomic_write(target,previous)
            except OSError as error:
                failures.append(f'{target}: {error}')
        if failures:
            atomic_write(backup / 'recovery-needed.txt','\n'.join(failures).encode('utf-8'))
            raise RuntimeError(f'Files are locked. Recovery copies are retained in {backup}.')
        atomic_write(backup / 'ROLLED_BACK', b'1')
        raise
    atomic_write(backup / 'COMMITTED', b'1')
    return backup


def recover_pending(root, aegisub):
    for journal in sorted([*(root / 'backups').glob('*/restore.json'), *backup_root(root).glob('*/restore.json')]):
        backup = journal.parent
        if (backup / 'COMMITTED').exists() or (backup / 'ROLLED_BACK').exists():
            continue
        entries = json.loads(journal.read_text(encoding='utf-8'))
        for item in reversed(entries):
            target = Path(item['target']).resolve()
            permitted = target == root / 'olympus.json' or aegisub and target.is_relative_to(aegisub)
            if not permitted:
                raise ValueError(f'Unexpected recovery target: {target}')
            if item['backup']:
                source = Path(item['backup']).resolve(strict=True)
                if not source.is_relative_to(backup.resolve()):
                    raise ValueError('Recovery source is outside its backup folder.')
                atomic_write(target, source.read_bytes())
            else:
                target.unlink(missing_ok=True)
        atomic_write(backup / 'ROLLED_BACK', b'1')
