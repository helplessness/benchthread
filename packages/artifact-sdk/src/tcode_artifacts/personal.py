"""Request-scoped personal tools and an optional single-process task delegate.

No listener, ambient API key or request context is needed for resuming a task.
Only the authenticated submit handler can create a new grant.
"""
from pathlib import Path
from types import SimpleNamespace

from .client import ArtifactIO
from .personal_tokens import PersonalTokens, current_owner, request_identity
from .space import MAX_MEMBERS, Problem, fingerprint, require
from .space_http import Repository, _owner_access, personal_access
from .transfers import SpaceClient


class PersonalFiles:
    """Adapter for existing v1 reference readers and result viewers."""
    def __init__(self):
        current_owner()
        self.io = ArtifactIO()

    def for_ref(self, ref):
        if ref.get('service_id') and ref['service_id'] != self.io.service_id:
            raise ValueError('file reference belongs to a different service')
        if 'space_id' in ref or 'version' in ref:
            with self.io.space() as files:
                files.stat(ref)
        return self

    def artifact_metadata(self, artifact_id):
        return self.io.check_input({'kind': 'artifact', 'artifact_id': artifact_id})

    def bundle_metadata(self, bundle_id):
        return self.io.check_input({'kind': 'artifact_bundle', 'bundle_id': bundle_id})

    def download_artifact(self, artifact_id, destination):
        return self.io.download_file(artifact_id, destination)

    def download_bundle(self, bundle_id, destination):
        return self.io.materialize({'kind': 'artifact_bundle', 'bundle_id': bundle_id}, destination)

    def register_local(self, path, *, workspace_id, **_):
        path = Path(path)
        if path.is_file():
            ref = self.io.upload_file(path, workspace_id=workspace_id)
            return {**ref, 'ref': ref}
        ref = self.io.upload_directory(path, workspace_id=workspace_id)
        return {**self.bundle_metadata(ref['bundle_id']), 'ref': ref}


def local_space_client(access):
    """Open a local transfer using an existing, checked member grant."""
    return _LocalWorker(access, None)


class _LocalWorker(SpaceClient):
    """Same version, limits, offsets, hash and publication checks as the HTTP worker."""
    def __init__(self, access, resolve):
        self._resolve = resolve
        self.exchange = None
        self._renewal = None
        self._access = access
        meta = access.invoke('open', {})
        self.io = SimpleNamespace(limit=access.store.max_store_bytes, max_files=MAX_MEMBERS)
        self.service = meta['service_id']
        self.binding, self.scope = meta['binding'], meta['space_id']
        self.traffic = {'embedded': {'read': 0, 'part': 0}}
        self.fallback = None

    def _replace_ticket(self, credential):
        require(self._resolve is not None, 403, 'wrong_channel')
        self._access = self._resolve(credential)
        return self._access.invoke('open', {})

    def call(self, action, *, chunk=None, **data):
        require(self._access is not None, 403, 'grant_closed')
        if self._renewal is not None:
            self._renew_if_due()
        result = self._access.invoke(action, dict(data, binding=self.binding), chunk or b'')
        if action in ('read', 'part'):
            self.traffic['embedded'][action] += len(result if action == 'read' else chunk)
        return result

    def close(self):
        self._access = None


class PersonalTasks:
    """Internal provider API. Persist the grant ID and owner, never their credentials."""

    def __init__(self, root, service, *, max_file_bytes=None, max_store_bytes=None):
        from .server import DEFAULT_FILE_LIMIT, DEFAULT_STORE_LIMIT
        self.tokens = PersonalTokens(root)
        self.repository = Repository(root, service,
                                     DEFAULT_FILE_LIMIT if max_file_bytes is None else max_file_bytes,
                                     DEFAULT_STORE_LIMIT if max_store_bytes is None else max_store_bytes,
                                     personal=True)

    def submit(self, execution, inputs, *, publish=True):
        owner = current_owner()
        _, credential, _, service = request_identity.get()
        require(service == self.repository.service_id and self.tokens.owner(credential) == owner,
                403, 'wrong_service')
        access = personal_access(self.repository, self.tokens, credential)
        output = dict(kind='artifact_bundle', name=execution, version='1') if publish else None
        job = access.invoke('delegate', dict(binding=access.binding, execution=execution, attempt=1,
                                             inputs=inputs, output=output))
        require(job['state'] == 'reading', 409, 'grant_closed')
        return job['id']

    def _binding(self, owner, execution, grant):
        access = _owner_access(self.repository, self.tokens, owner)
        require(fingerprint(access.scope, execution, 1) == grant, 403, 'wrong_binding')
        return access, dict(binding=access.binding, id=grant)

    def release_failed(self, owner, execution, grant):
        """Release only an uncomputed personal grant after a durable negative receipt."""
        access, params = self._binding(owner, execution, grant)
        access.invoke('revoke', dict(params, only_uncomputed=True))

    def lease(self, owner, execution, grant):
        access, params = self._binding(owner, execution, grant)
        job = access.invoke('job', params)
        if job['state'] == 'published':
            return job['transfer']['ref'], None
        if job['state'] not in ('reading', 'computed', 'publishing'):
            raise Problem(403, 'grant_closed')
        def renew():
            return access.invoke('rotate', params)

        def resolve(credential):
            return personal_access(self.repository, self.tokens, credential)

        ticket = renew()
        return None, _LocalWorker(resolve(ticket['credential']), resolve)._renew_before(ticket, renew)
