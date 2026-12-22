"""Isolated input copies and durable output snapshots for registered workers."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .client import _open_file
from .space import MAX_BYTES, MAX_MEMBERS, SEGMENT, fingerprint, name, require
from .transfers import describe, staged_file


def prepare(files, fields, arguments, root):
    """Only explicit references, including ordered lists. Repeated versions are read once."""
    root = Path(root)
    root.mkdir(mode=0o700)
    ready = dict(arguments)
    resolved = {}

    def fetch(ref, kind):
        allowed = {'file': ('artifact',), 'directory': ('artifact_bundle',),
                   'file_or_directory': ('artifact', 'artifact_bundle')}
        require(isinstance(ref, dict) and ref.get('kind') in allowed[kind], 400, 'wrong_input_type')
        identity = fingerprint(ref)
        if identity not in resolved:
            receipt = files.stat(ref)
            leaf = name(receipt['manifest']['name'], leaf=True)
            dest = root / f'item-{len(resolved)}' / leaf
            files.materialize(ref, dest)
            if ref['kind'] == 'artifact_bundle':
                for member in receipt['manifest']['files']:
                    (dest / member['relative_path']).chmod(0o400)
            else:
                dest.chmod(0o400)
            resolved[identity] = str(dest)
        return resolved[identity]

    for field in fields:
        key = field['pointer'][1:]
        if key not in ready or ready[key] is None:
            continue
        value = ready[key]
        if isinstance(value, list):
            ready[key] = [fetch(v, field['kind']) for v in value]
        else:
            ready[key] = fetch(value, field['kind'])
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
