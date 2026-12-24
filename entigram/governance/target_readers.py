"""Optional read-only SDK bindings. No provider imports, credentials or agent-selected URLs."""
from __future__ import annotations

import re
import time

from .runtime_safety import TargetSample, target_outcome


def github_release_outcome(repo, *, tag, deadline=15):
    """Bind one PyGithub Repository and a host-selected tag. Resolve the actual Git ref."""
    repository = repo.full_name
    if not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}", tag):
        raise ValueError("Expected a fixed release tag")

    def read(identity):
        if identity != {"repository": repository, "tag": tag} or repo.full_name != repository:
            raise ValueError("Unexpected release")
        release = repo.get_release(tag)
        ref = repo.get_git_ref("tags/" + tag)
        if ref.ref != "refs/tags/" + tag:
            raise ValueError("Unexpected reference")
        obj = ref.object
        if obj.type == "tag":
            annotated = repo.get_git_tag(obj.sha)
            if annotated.sha != obj.sha or annotated.tag != tag:
                raise ValueError("Unexpected annotated tag")
            obj = annotated.object
        if obj.type != "commit":
            raise ValueError("Expected a tag pointing to a commit")
        fields = dict(repository=repo.full_name, tag=release.tag_name, commit=obj.sha,
                      published=release.draft is False and release.published_at is not None)
        return TargetSample(time.time(), fields)

    return target_outcome("github.release", read, deadline=deadline)


def kubernetes_rollout_outcome(apps, *, namespace, deployment, deadline=15):
    """Read a fixed single-container Deployment with the host's AppsV1Api client."""
    for name in (namespace, deployment):
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", name):
            raise ValueError("Expected a fixed deployment and namespace")

    def read(identity):
        if identity != {"namespace": namespace, "deployment": deployment}:
            raise ValueError("Unexpected deployment")
        item = apps.read_namespaced_deployment(name=deployment, namespace=namespace, _request_timeout=deadline)
        meta, spec, status = item.metadata, item.spec, item.status
        container, = spec.template.spec.containers
        _, separator, digest = container.image.rpartition("@")
        current = (meta.deletion_timestamp is None and spec.paused is not True and
                   all(type(v) is int and v == spec.replicas for v in
                       (status.updated_replicas, status.available_replicas, status.replicas)))
        fields = dict(namespace=meta.namespace, deployment=meta.name, generation=meta.generation,
                      image_digest=digest if separator else "", replicas=spec.replicas,
                      observed_generation=status.observed_generation,
                      ready_replicas=status.ready_replicas if current else 0)
        return TargetSample(time.time(), fields)

    if type(deadline) is not int or deadline < 1:
        raise ValueError("Expected a positive request deadline")
    return target_outcome("cloud.rollout", read, deadline=deadline)
