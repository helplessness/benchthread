"""Use the existing Artifact HTTP API, with locally configured service routing."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import ssl
import stat
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import httpx

_WINDOWS = os.name == 'nt'


def is_loopback_url(url: str) -> bool:
    """Match only explicit loopback endpoints. Do not resolve remote hostnames."""
    endpoint = urlsplit(url)
    if endpoint.scheme not in ('http', 'https') or endpoint.username is not None:
        return False
    host = endpoint.hostname
    if host == 'localhost':
        return True
    if not host or '%' in host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def direct_tls(url: str) -> dict:
    """Use the operator's CA bundle without enabling ambient proxies or redirects."""
    bundle = os.environ.get("SSL_CERT_FILE")
    if not bundle or urlsplit(url).scheme != "https":
        return {}
    # Never look up trust material relative to a user workspace. The server
    # cannot supply or override this path in its discovery response.
    if not os.path.isabs(bundle):
        raise ValueError("SSL_CERT_FILE must be absolute")
    try:
        return {"verify": ssl.create_default_context(cafile=bundle)}
    except (ValueError, OSError):
        raise ValueError("Cannot load the configured CA bundle") from None


def _local_path(path):
    if _WINDOWS:
        from .windows_paths import absolute_path
        return Path(absolute_path(path))
    return Path(os.path.abspath(path))


@contextmanager
def _new_file(path):
    if _WINDOWS:
        from .windows_io import new_file
        with new_file(path) as stream:
            yield stream
        return
    with _parent(path, create=True) as (parent, name):
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                yield stream
        except BaseException:
            os.unlink(name, dir_fd=parent)
            raise


@contextmanager
def _open_file(path):
    if _WINDOWS:
        from .windows_io import open_file
        with open_file(path) as stream:
            yield stream
        return
    with _parent(path) as (parent, name):
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISLNK(before.st_mode):
            raise OSError('symlink source denied')
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError('expected a regular file with one link')
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, 'rb') as stream:
            after = os.fstat(fd)
            if not os.path.samestat(before, after) or after.st_nlink != 1 or not stat.S_ISREG(after.st_mode):
                raise ValueError('upload source changed')
            yield stream


@contextmanager
def _new_directory(path):
    if _WINDOWS:
        from .windows_io import new_directory
        with new_directory(path):
            yield
        return
    with _parent(path, create=True) as (parent, name):
        os.mkdir(name, 0o700, dir_fd=parent)
    yield


def _scan_files(root, *, max_files):
    if _WINDOWS:
        from .windows_io import scan_files
        yield from scan_files(root, max_files=max_files)
        return
    with _parent(root) as (parent, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            for current, directories, names, directory_fd in os.fwalk('.', dir_fd=descriptor, follow_symlinks=False):
                for entry in directories + names:
                    info = os.stat(entry, dir_fd=directory_fd, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                        raise ValueError('symlinks and special files are not allowed')
                    if stat.S_ISREG(info.st_mode):
                        yield (Path(current) / entry).as_posix(), info
        finally:
            os.close(descriptor)


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value):
        raise ValueError('invalid artifact, bundle or service ID')
    return value


def _relative(value):
    if not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
        raise ValueError('unsafe bundle path')
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {'', '.', '..'} for part in value.split('/')) or ':' in path.parts[0]:
        raise ValueError('unsafe bundle path')
    return path


@contextmanager
def _parent(path, *, create=False):
    """Walk anchored descriptors: never follow parent or final symlinks."""
    if not hasattr(os, 'O_NOFOLLOW') or os.open not in os.supports_dir_fd:
        raise RuntimeError('secure file I/O requires POSIX dir_fd and O_NOFOLLOW')
    path = Path(os.path.abspath(path))
    descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor, path.name
    finally:
        os.close(descriptor)


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class ArtifactIO:
    """Synchronous, bounded file I/O. References never select arbitrary URLs."""

    def __init__(self, base_url=None, *, token=None, service_id=None, services=None,
                 max_bytes=None, max_files=None, timeout=300, transport=None):
        from .personal_tokens import request_identity
        identity = request_identity.get()
        self._personal = identity is not None
        if identity is not None:
            _, credential, local_url, local_id = identity
            if not local_url:
                raise ValueError('this personal MCP has no file service')
            if any(v is not None for v in (base_url, token, services, service_id, transport)):
                raise ValueError('personal file service is fixed by the authenticated request')
            base_url, token, service_id, services = local_url, credential, local_id, {}
        self._explicit_url = base_url is not None
        self.url = base_url if base_url is not None else os.environ.get('TMCP_ARTIFACT_SERVICE_URL', '')
        self.token = token if token is not None else os.environ.get('TMCP_ARTIFACT_API_TOKEN', '')
        self.service_id = service_id if service_id is not None else os.environ.get('TMCP_ARTIFACT_SERVICE_ID', '')
        self.services = services if services is not None else json.loads(os.environ.get('TMCP_ARTIFACT_SERVICES', '{}'))
        if not isinstance(self.services, dict):
            raise ValueError('services must be a mapping of trusted service IDs')
        self.limit = int(max_bytes if max_bytes is not None else os.environ.get('EXAMPLE_MAX_BYTES', 500 * 1024 * 1024))
        self.max_files = int(max_files if max_files is not None else os.environ.get('EXAMPLE_MAX_FILES', 10000))
        self.timeout, self.transport = timeout, transport
        if self.limit < 1 or self.max_files < 1 or timeout <= 0:
            raise ValueError('limits and timeout must be positive')
        self._endpoint(self.service_id)

    def _endpoint(self, service_id):
        if service_id:
            _identifier(service_id)
        url, token = self.url, self.token
        if service_id in self.services:
            config = self.services[service_id]
            if not isinstance(config, dict):
                raise ValueError('service configuration must be an object')
            url, name = config.get('url', ''), config.get('token_env', '')
            if not isinstance(name, str) or (name and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name)):
                raise ValueError('invalid token_env')
            token = os.environ.get(name, '') if name else ''
            if name and not token:
                raise ValueError('Artifact service credential is not configured')
            if self._explicit_url and service_id == self.service_id and self.url.rstrip('/') != str(url).rstrip('/'):
                raise ValueError('default Artifact service identity conflicts with URL')
        elif service_id and service_id != self.service_id:
            raise ValueError('unknown Artifact service_id')
        if not isinstance(url, str):
            raise ValueError('invalid Artifact service URL')
        parsed = urlsplit(url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('invalid Artifact service URL')
        parsed.port  # Validate port without exposing credentials in an exception.
        return url.rstrip('/'), {'X-Artifact-Token': token} if token else {}

    def _client(self, service_id):
        url, headers = self._endpoint(service_id)
        # A clean macOS child can still inherit the system proxy without NO_PROXY.
        direct = self._personal or str(self.token).startswith(('job.', 'work.')) or is_loopback_url(url)
        return httpx.Client(base_url=url + '/', headers=headers, timeout=self.timeout,
                            follow_redirects=False, transport=self.transport,
                            trust_env=not direct,
                            **(direct_tls(url) if direct and self.transport is None else {}))

    def _request(self, method, path, *, service_id, **kwargs):
        with self._client(service_id) as client:
            response = client.request(method, path.lstrip('/'), **kwargs)
            response.raise_for_status()
            result = response.json()
        if not isinstance(result, dict):
            raise ValueError('Artifact response must be an object')
        actual = (result.get('ref') or {}).get('service_id')
        if actual and actual != service_id:
            raise ValueError('Artifact service identity mismatch')
        return result

    def request(self, method, path, **kwargs):
        """Compatibility entry for the original single-service example."""
        return self._request(method, path, service_id=self.service_id, **kwargs)

    def download_file(self, identifier, destination, *, service_id=None, max_bytes=None, expected_metadata=None):
        selected = self.service_id if service_id is None else service_id
        key = _identifier(identifier)
        meta = self._request('GET', f'/api/v1/artifacts/{key}', service_id=selected)
        limit = self.limit if max_bytes is None else min(self.limit, max_bytes)
        size, digest = meta.get('size'), meta.get('sha256')
        if type(size) is not int or size < 0 or size > limit or not isinstance(digest, str) or not re.fullmatch('[0-9a-fA-F]{64}', digest):
            raise ValueError('invalid artifact metadata or size limit exceeded')
        if expected_metadata is not None and (size != expected_metadata.get('size') or digest.lower() != str(expected_metadata.get('sha256', '')).lower()):
            raise ValueError('bundle and artifact metadata integrity mismatch')
        target = _local_path(destination)
        with _new_file(target) as output, self._client(selected) as client:
            count, checksum = 0, hashlib.sha256()
            with client.stream('GET', f'api/v1/artifacts/{key}/content') as response:
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    count += len(chunk)
                    if count > limit or count > size:
                        raise ValueError('artifact size limit exceeded')
                    output.write(chunk)
                    checksum.update(chunk)
            if count != size or checksum.hexdigest() != digest.lower():
                raise ValueError('artifact integrity mismatch')
        return target

    def check_input(self, ref):
        """Validate access to an input before admitting an asynchronous job."""
        kinds = {'artifact': ('artifacts', 'artifact_id'), 'artifact_bundle': ('bundles', 'bundle_id')}
        if not isinstance(ref, dict) or ref.get('kind') not in kinds:
            raise ValueError('expected ArtifactRef or BundleRef')
        collection, field = kinds[ref['kind']]
        return self._request('GET', f'/api/v1/{collection}/{_identifier(ref.get(field))}',
                             service_id=ref.get('service_id') or self.service_id)

    @classmethod
    def site_space(cls, origin, *, token, service_id, max_bytes=None, max_files=None, timeout=60, transport=None):
        """Open the external application's own site files on a fixed HTTPS origin.

        Never borrow credentials, tenant mappings or local exchange paths from
        a personal MCP. Passing a worker ticket or desktop token is an error.
        """
        from .transfers import SpaceClient
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                or origin.rstrip("/") != "https://" + url.netloc or url.path not in ("", "/")
                or any(ord(ch) <= 32 or ch in "\\@?#" for ch in origin)
                or not isinstance(token, str) or not re.fullmatch(r"tc1\.[A-Za-z0-9_-]{43}", token)):
            raise ValueError("expected a fixed HTTPS site and a client credential")
        io = cls(origin, token="", service_id=service_id, services={}, max_bytes=max_bytes,
                 max_files=max_files, timeout=timeout, transport=transport)
        return SpaceClient(io, _site_token=token)

    def space(self, *, exchange=None):
        """Open the authenticated HTTP space for this exact credential and route."""
        from .transfers import SpaceClient
        return SpaceClient(self, exchange=exchange)

    def delegate_job(self, *args, inputs=None, execution=None, attempt=1, output=None, data_dir=None):
        """Issue a narrow worker credential at the file service. Never expose it as a tool result."""
        if execution is None and output is None and attempt == 1:
            if len(args) == 2 and data_dir is None and inputs is None:
                data_dir, inputs = args
            elif len(args) == 1 and data_dir is None and inputs is not None:
                data_dir = args[0]
            elif args:
                raise TypeError('execution required')
            if data_dir is not None and inputs is not None:
                return self._delegate_v1(data_dir, inputs)
        if execution is None or data_dir is not None or len(args) > 1 or args and inputs is not None:
            raise TypeError('expected input references and execution')
        inputs = args[0] if args else inputs
        with self.space() as space:
            return space.call('delegate', execution=execution, attempt=attempt, inputs=inputs, output=output)

    def _delegate_v1(self, data_dir, inputs):
        """Local combined-service worker only. Keep returned credential out of MCP results."""
        from .personal_tokens import PersonalTokens, current_owner
        owner = current_owner()
        if not self._personal:
            raise ValueError('personal request required')
        # Old callers explicitly requested the combined v1 interface.
        # An HTTP error on the new API can never select this adapter.
        PersonalTokens._path(data_dir, create=False)
        tokens = PersonalTokens(data_dir)
        if tokens.owner(self.token) != owner:
            raise ValueError('wrong file owner')
        reads = set()
        for ref in inputs:
            if 'space_id' in ref or 'version' in ref:
                raise ValueError('versioned inputs require an HTTP job grant')
            metadata = self.check_input(ref)
            if ref['kind'] == 'artifact_bundle':
                if metadata.get('state') != 'ready':
                    raise ValueError('input bundle is not complete')
                reads.add('/api/v1/bundles/' + _identifier(ref['bundle_id']))
                ids = [item['artifact_id'] for item in metadata['files']]
            else:
                ids = [ref['artifact_id']]
            for key in ids:
                path = '/api/v1/artifacts/' + _identifier(key)
                reads.update((path, path+'/content'))
        bundle = self.request('POST', '/api/v1/bundles', json={})
        return tokens.delegate_files(reads, _identifier(bundle['bundle_id']), credential=self.token)

    def materialize(self, ref, destination):
        if isinstance(ref, dict) and (ref.get('space_id') or str(self.token).startswith('work.')):
            with self.space() as space:
                return space.materialize(ref, destination)
        if not isinstance(ref, dict):
            raise ValueError('expected ArtifactRef or BundleRef')
        if not isinstance(ref.get('service_id', ''), str):
            raise ValueError('service_id must be a string')
        selected = ref.get('service_id', '') or self.service_id
        self._endpoint(selected)
        if ref.get('kind') == 'artifact':
            return self.download_file(ref.get('artifact_id'), destination, service_id=selected)
        if ref.get('kind') != 'artifact_bundle':
            raise ValueError('expected ArtifactRef or BundleRef')
        key = _identifier(ref.get('bundle_id'))
        bundle = self._request('GET', f'/api/v1/bundles/{key}', service_id=selected)
        files = bundle.get('files')
        if bundle.get('state') != 'ready' or not isinstance(files, list) or len(files) > self.max_files:
            raise ValueError('bundle not ready or too many files')
        paths, total = set(), 0
        for item in files:
            path = _relative(item['relative_path'])
            if str(path) in paths:
                raise ValueError('duplicate bundle path')
            paths.add(str(path))
            _identifier(item.get('artifact_id'))
            if type(item.get('size')) is not int or item['size'] < 0:
                raise ValueError('invalid bundle size')
            total += item['size']
        if total > self.limit:
            raise ValueError('bundle exceeds total size limit')
        if _WINDOWS:
            from .windows_paths import bundle_paths
            bundle_paths([item['relative_path'] for item in files])
        root = _local_path(destination)
        with _new_directory(root):
            downloaded = 0
            for item in files:
                self.download_file(item['artifact_id'], root / str(_relative(item['relative_path'])),
                                   service_id=selected, max_bytes=self.limit - downloaded, expected_metadata=item)
                downloaded += item['size']  # actual streamed size has already been verified
        return root

    def _upload(self, path, method, endpoint, *, expected=None, **kwargs):
        path = _local_path(path)
        with _open_file(path) as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > self.limit or (expected and _identity(before) != expected):
                raise ValueError('upload source changed, not a regular file, or exceeds size limit')
            result = self._request(method, endpoint, service_id=self.service_id, files={'file': (path.name, stream)}, **kwargs)
            if _identity(os.fstat(stream.fileno())) != _identity(before):
                raise ValueError('upload source changed during transfer')
            return result

    def _ref(self, kind, key, response):
        result = {'kind': kind, key: _identifier(response.get(key))}
        if self.service_id:
            result['service_id'] = self.service_id
        return result

    def upload_file(self, source, *, workspace_id='third-party'):
        return self._ref('artifact', 'artifact_id', self._upload(source, 'POST', '/api/v1/artifacts', data={'workspace_id': workspace_id}))

    def upload_named_file(self, source, remote_path):
        """Create a file at a service-relative path and return its pinned reference."""
        response = self._upload(source, 'PUT', '/api/v1/files/by-path', params={'path': _relative(remote_path).as_posix()})
        return self._ref('artifact', 'artifact_id', response)

    def file_ref_by_path(self, remote_path):
        """Resolve a service-relative path once before submitting a task."""
        response = self.request('GET', '/api/v1/files/by-path', params={'path': _relative(remote_path).as_posix()})
        return self._ref('artifact', 'artifact_id', response)

    def upload_directory(self, source, *, workspace_id='third-party'):
        root = _local_path(source)
        files, total = [], 0
        for relative, info in _scan_files(root, max_files=self.max_files):
            files.append((relative, _identity(info)))
            total += info.st_size
            if len(files) > self.max_files or total > self.limit:
                raise ValueError('output exceeds upload limit')
        if _WINDOWS:
            from .windows_paths import bundle_paths
            bundle_paths([relative for relative, _ in files])
        bundle = self.request('POST', '/api/v1/bundles', json={'name': root.name, 'workspace_id': workspace_id})
        key = _identifier(bundle.get('bundle_id'))
        for relative, expected in sorted(files):
            self._upload(root / relative, 'PUT', f'/api/v1/bundles/{key}/files', expected=expected, params={'relative_path': relative})
        completed = self.request('POST', f'/api/v1/bundles/{key}/complete', json={'expected_files': len(files)})
        if completed.get('state') != 'ready':
            raise ValueError('output bundle was not finalized')
        return self._ref('artifact_bundle', 'bundle_id', bundle)
