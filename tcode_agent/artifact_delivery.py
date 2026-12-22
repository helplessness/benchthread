"""The managed-site path ends at a manifest until the local user selects members.

Only the trusted site adapter builds this record. Neither a target's result nor
a service name picks credentials. No URLs in the record are used for requests.
"""
from __future__ import annotations

from .artifact_sdk import sdk


def site_managed(workspace):
    catalog = workspace.get("artifact_catalog") or {}
    return ("site_delivery" in workspace or workspace.get("artifact_source") == "site"
            or isinstance(catalog, dict) and catalog.get("source") == "site")


def publication(access, *, job, issuer, tenant, user):
    """Return a credential-free result after verifying its authoritative job receipt."""
    sdk()
    from tcode_artifacts.space import fingerprint, inspect_receipt, require
    service = access.store.service_id
    scope = fingerprint(issuer.origin, issuer.instance, tenant, user, service)
    require(access.scope == scope, 403, "wrong_site")
    receipt = access.invoke("job", {"binding": access.binding, "id": job})
    require(receipt["state"] == "published", 409, "publication_pending")
    sealed = inspect_receipt(receipt["transfer"], service, scope)
    require(sealed["id"] == receipt["publication"], 409, "publication_changed")
    access.invoke("verify", {"binding": access.binding, "ref": sealed["ref"]})
    return {"source": "site", "service_id": service, "space_id": scope, "job": job,
            "publication": receipt["publication"], "origin": issuer.origin, "instance": issuer.instance,
            "tenant": tenant, "user": user, "receipt": sealed}


def manifest_only(delivery):
    """Same operation at first completion, reconnect and recovery. Never touch the filesystem."""
    sdk()
    from tcode_artifacts.space import digest, fingerprint, inspect_receipt, require
    require(isinstance(delivery, dict) and delivery.get("source") == "site", 403, "missing_site")
    scope = fingerprint(*(delivery[k] for k in ("origin", "instance", "tenant", "user", "service_id")))
    require(scope == delivery["space_id"], 403, "wrong_site")
    digest(delivery["job"])
    entry = inspect_receipt(delivery["receipt"], delivery["service_id"], scope)
    require(entry["id"] == digest(delivery["publication"]), 409, "publication_changed")
    catalog = {"source": "site", "service_id": delivery["service_id"], "ref": entry["ref"],
               "total_files": entry["count"], "total_size": entry["size"],
               "files": entry["manifest"]["files"]}
    return {"artifact_source": "site", "transfer_state": "catalog", "artifact_catalog": catalog,
            "artifacts": [], "output_root": "", "returned_file_preview": []}


def use_at_site(delivery, access):
    """Recheck current rights. An old manifest is not a future read authorization."""
    ref = manifest_only(delivery)["artifact_catalog"]["ref"]
    if access.scope != delivery["space_id"]:
        raise ValueError("请在原站点和账号下使用此文件")
    receipt = access.invoke("job", {"binding": access.binding, "id": delivery["job"]})
    if receipt.get("transfer") != delivery["receipt"] or receipt["state"] != "published":
        raise ValueError("原发布已变化")
    access.invoke("verify", {"binding": access.binding, "ref": ref})
    return ref


def local_ready(workspace):
    if not site_managed(workspace):
        # A deferred direct bundle can have a ready manifest and no local
        # members. Keep the direct query API available without releasing a DAG.
        if workspace.get("artifact_catalog") or workspace.get("remote_catalog"):
            return bool(workspace.get("transfer_state") == "ready" and workspace.get("artifact_recovery")
                        and workspace.get("artifacts") and workspace.get("output_root"))
        return workspace.get("transfer_state") == "ready"
    # An arbitrary result cannot supply local paths or turn 'ready' into a
    # grant. The desktop controller reopens the original generation and hashes
    # all required members, including on retry and after a process restart.
    try:
        from .server.desktop_files import local_dependencies
        return local_dependencies(workspace)
    except Exception:
        return False
