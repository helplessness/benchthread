"""Isolated input copies and durable output snapshots for registered workers."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .client import _open_file
from .space import MAX_BYTES, MAX_MEMBERS, SEGMENT, fingerprint, name, require
from .transfers import describe, staged_file


_KINDS = {'file': ('artifact',), 'directory': ('artifact_bundle',),
          'file_or_directory': ('artifact', 'artifact_bundle')}


def input_layout(fields, arguments):
    """Validate all bindings before I/O. Return first-use refs and scalar/list slot indices.

    Workspaces and read-only result views must agree on item-N, including
    across absent optional fields, duplicate versions and ordered lists.
    """
    unique, positions, slots = [], {}, {}
    seen = set()
    for field in fields:
        pointer = field.get('pointer')
        allowed = _KINDS.get(field.get('kind'))
        require(isinstance(pointer, str) and pointer.startswith('/') and len(pointer) > 1
                and '/' not in pointer[1:] and pointer not in seen and allowed
                and field.get('transport', 'artifact') == 'artifact', 400, 'wrong_input_field')
        seen.add(pointer)
        key = pointer[1:]
        value = arguments.get(key)
        if value is None:
            continue
        indices = []
        for ref in value if isinstance(value, list) else (value,):
            require(isinstance(ref, dict) and ref.get('kind') in allowed, 400, 'wrong_input_type')
            identity = fingerprint(ref)
            if identity not in positions:
                positions[identity] = len(unique)
                unique.append(ref)
            indices.append(positions[identity])
        slots[key] = indices if isinstance(value, list) else indices[0]
    return unique, slots


def prepare(files, fields, arguments, root, *, required_formats=None):
    """Only explicit references, including ordered lists. Repeated versions are read once."""
    refs, slots = input_layout(fields, arguments)
    # A version can fill multiple roles. Check every strict role (including
    # every directory member) before the first body read. Reuse each stat.
    checked = {}
    for key, extensions in (required_formats or {}).items():
        slot = slots.get(key, [])
        suffixes = tuple(ext.lower() for ext in extensions)
        for index in slot if isinstance(slot, list) else (slot,):
            if index not in checked:
                checked[index] = files.stat(refs[index])
            members = checked[index]['manifest']['files']
            require(members and all(m['relative_path'].lower().endswith(suffixes) for m in members),
                    400, 'wrong_file_format')
    root = Path(root)
    root.mkdir(mode=0o700)
    paths = []
    for index, ref in enumerate(refs):
        receipt = checked[index] if index in checked else files.stat(ref)
        leaf = name(receipt['manifest']['name'], leaf=True)
        dest = root / f'item-{index}' / leaf
        files.materialize(ref, dest)
        if ref['kind'] == 'artifact_bundle':
            for member in receipt['manifest']['files']:
                (dest / member['relative_path']).chmod(0o400)
        else:
            dest.chmod(0o400)
        paths.append(str(dest))
    ready = dict(arguments)
    for key, slot in slots.items():
        ready[key] = [paths[i] for i in slot] if isinstance(slot, list) else paths[slot]
    return ready


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def retain(source, output_root, private_copy, execution, *, limit=MAX_BYTES, members=MAX_MEMBERS):
    """A stopped runner can only publish a result directory inside its assigned output.

    Snapshot outside the runner's mount. Partial/unconfirmed copies are not receipts.
    Never publish the entire workspace or symlinks, hard links or special files.
    """
    source, output_root, private_copy = map(Path, (source, output_root, private_copy))
    require(source.is_absolute() and source.resolve(strict=True) == source
            and source.is_dir() and source.is_relative_to(output_root)
            and output_root.resolve(strict=True) == output_root
            and not private_copy.is_relative_to(output_root), 403, 'output_denied')
    plan = describe(source, title=execution, limit=limit)
    require(len(plan['files']) <= members, 413, 'too_many_members')
    private_copy.mkdir(mode=0o700)
    for item in plan['files']:
        dst = private_copy / item['relative_path']
        size, checksum = 0, hashlib.sha256()
        with _open_file(source / item['relative_path']) as inp, staged_file(dst) as out:
            while block := inp.read(SEGMENT):
                size += len(block)
                require(size <= item['size'], 409, 'output_changed')
                out.write(block)
                checksum.update(block)
            require(size == item['size'] and checksum.hexdigest() == item['sha256'], 409, 'output_changed')
            os.fchmod(out.fileno(), 0o400)
        dst.chmod(0o400)
    for parent, _, _ in os.walk(private_copy, topdown=False):
        _sync(parent)
    _sync(private_copy.parent)
    return plan
