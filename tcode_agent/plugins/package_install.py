"""安装用户导入的隔离插件包；静态校验，不执行插件代码。"""
from pathlib import Path, PurePosixPath
import json
import shutil
import stat
import tempfile
import zipfile

from ..atomic_storage import file_transaction, publish_directory
from ..plugin_sdk._naming import workspace_plugin_name
from ..plugin_sdk.package import OpenPackage, open_package
from ..plugin_sdk.testing import _contract_test_entry, _validate_plugin_workflows
from .configuration import read_plugin_config
from .manifest import PLUGIN_MANIFEST_FILENAME, PluginManifest

MAX_PACKAGE_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
MAX_PACKAGE_FILES = 2000


def delete_package(manager, name: str) -> dict:
    """Delete only an unloaded workspace import, never jobs or result directories."""
    from .registry import PluginRegistry
    from ..runtime.workspace_registry import registry_workspace
    from .async_targets import store
    workspace_plugin_name(name)
    workspace = Path(manager.workdir).resolve()
    base = workspace / '.tcode' / 'installed-plugins'
    target = base / name
    config = Path(manager.config_path)
    if config != workspace / '.tcode' / 'plugins.json':
        raise ValueError('只允许删除当前工作区导入的插件')
    for path in (workspace / '.tcode', base, target, config,
                 Path(str(config) + '.lock'), base / 'install.lock',
                 workspace / '.tcode' / 'plugin-async-targets.sqlite'):
        if path.is_symlink():
            raise ValueError('删除目标或配置不能是符号链接')
    if not target.is_dir():
        raise FileNotFoundError('当前工作区没有此插件的安装目录')
    with file_transaction(base / 'install'), file_transaction(config):
        with registry_workspace(workspace):
            if PluginRegistry.get(name) is not None:
                raise ValueError('请先停用插件，再删除安装文件')
        original = read_plugin_config(config)
        entries = original.get('plugins', [])
        matches = [p for p in entries if p.get('name') == name]
        if len(matches) != 1 or Path(matches[0].get('path', '')).resolve() != target:
            raise ValueError('插件登记路径与当前工作区安装目录不一致')
        updated = {**original, 'plugins': [p for p in entries if p.get('name') != name]}
        with store(workspace) as db:
            rows = db.execute('SELECT data FROM bindings WHERE plugin=?', (name,)).fetchall()
            if any(json.loads(row[0]).get('active') for row in rows):
                raise ValueError('请先停用此插件的异步目标，再删除插件')
            # Quarantine allows a failed configuration write to restore the package.
            with tempfile.TemporaryDirectory(prefix='.delete-', dir=base) as staging:
                staged = Path(staging) / name
                target.rename(staged)
                try:
                    db.execute('DELETE FROM bindings WHERE plugin=?', (name,))
                    manager._write_json_file(config, updated)
                    db.commit()
                except Exception:
                    db.rollback()
                    staged.rename(target)
                    manager._write_json_file(config, original)
                    raise
                shutil.rmtree(staged)
    return {'name': name, 'results_preserved': True}


def _validate_import_members(infos: list[zipfile.ZipInfo]) -> None:
    if len(infos) > MAX_PACKAGE_FILES or sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
        raise ValueError('插件包解压后过大或文件过多')
    canonical = set()
    for info in infos:
        path = PurePosixPath(info.filename)
        mode = info.external_attr >> 16
        if (not info.filename or path.as_posix() != info.filename or ':' in info.filename
                or info.flag_bits & 1 or stat.S_IFMT(mode) not in (0, stat.S_IFREG)):
            raise ValueError('插件包包含不支持的路径或文件类型')
        key = info.filename.casefold()
        if key in canonical:
            raise ValueError('插件包包含重复或大小写冲突路径')
        canonical.add(key)
    for name in canonical:
        if any(parent.as_posix() in canonical for parent in PurePosixPath(name).parents if parent.as_posix() != '.'):
            raise ValueError('插件包包含文件与目录冲突路径')


def unpack_checked(package: OpenPackage, root: Path) -> PluginManifest:
    package.unpack(root)
    manifest_path = root / PLUGIN_MANIFEST_FILENAME
    manifest = PluginManifest.from_dict(package.manifest, package_root=root, manifest_path=manifest_path)
    errors: list[str] = []
    _validate_plugin_workflows(root, manifest.name, manifest.workflows, errors=errors)
    if manifest.entry:
        errors.extend(error.message for error in _contract_test_entry(root, manifest.entry_module))
    if errors:
        raise ValueError('插件校验失败：' + '; '.join(errors))
    # Imported archives never establish publisher identity or host trust.
    document = {**package.manifest, 'requestedTrust': 'isolated'}
    manifest_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8',
    )
    return manifest


def _check_update(manager, name, target):
    from ..runtime.workspace_registry import registry_workspace
    from .registry import PluginRegistry
    from .async_targets import store

    with registry_workspace(manager.workdir):
        entries = [p for p in read_plugin_config(manager.config_path).get('plugins', []) if p.get('name') == name]
        if (len(entries) != 1 or entries[0].get('enabled') is not False
                or Path(entries[0].get('path', '')) != target or PluginRegistry.get(name) is not None):
            raise ValueError('请先在插件列表中停用当前版本，再更新')
    with store(Path(manager.workdir)) as db:
        rows = db.execute('SELECT data FROM bindings WHERE plugin=?', (name,))
        if any(json.loads(row[0]).get('active') for row in rows):
            raise ValueError('请先停用此插件的异步目标，再更新')


def install_package(manager, package: Path, *, release=None) -> dict:
    """校验后发布到当前工作区，登记为禁用；同名插件不覆盖。"""
    with open_package(package, max_bytes=MAX_PACKAGE_BYTES, validate_members=_validate_import_members) as opened:
        return _install_open_package(manager, opened, release=release)


def _install_open_package(manager, package: OpenPackage, *, release=None) -> dict:
    info = package.info
    name = workspace_plugin_name(package.manifest.get('name'))
    if release and (release.name != name or release.tag != info['version'] or release.digest != info['sha256']):
        raise ValueError('插件包与所选版本不一致')
    workspace = Path(manager.workdir).resolve()
    base = workspace / '.tcode' / 'installed-plugins'
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in (workspace / '.tcode', base):
        if directory.is_symlink():
            raise ValueError('插件安装目录不能是符号链接')
        directory.mkdir(exist_ok=True, mode=0o700)
    config_path = Path(manager.config_path)
    if not config_path.resolve().is_relative_to(workspace) or any(path.is_symlink() for path in (
        config_path, Path(str(config_path) + '.lock'), base / 'install.lock',
    )):
        raise ValueError('插件登记文件必须位于当前工作区，且不能是符号链接')
    with file_transaction(base / 'install'):
        target = base / name
        configured = manager._load_configured_plugins()
        replacing = bool(release and release.previous)
        if target.is_symlink() or (not replacing and (
                target.exists() or any(str(p.get('name', '')).lower() == name for p in configured))):
            raise FileExistsError('同名插件已存在；为避免覆盖，请先处理旧插件或使用新的插件名称')
        with tempfile.TemporaryDirectory(prefix='.stage-', dir=base) as staging:
            root = Path(staging) / 'plugin'
            manifest = unpack_checked(package, root)
            if release is None:
                with publish_directory(root, target):
                    manager.persist_plugin_enabled_state(name=name, path=str(target), enabled=False, config={})
            else:
                from ..resource_packages import register_directory
                with file_transaction(config_path):
                    if replacing:
                        _check_update(manager, name, target)
                    with register_directory(root, target, release) as origin:
                        manager._persist_plugin_enabled_state(
                            name=name, path=str(target), enabled=False, config=None if replacing else {},
                            permissions={}, panel_grants=[], distribution=origin)
    return {'name': name, 'version': info['version'], 'path': str(target),
            'sha256': info['sha256'], 'status': 'installed-disabled',
            'async_targets': bool(manifest.async_targets), 'publisher_verified': False}
