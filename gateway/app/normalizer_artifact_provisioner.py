from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from importlib import metadata, util
from pathlib import Path, PurePosixPath
from typing import Protocol
from uuid import uuid4

from app.docling_evidence_normalizer import (
    PDF_MEDIA_TYPE,
    LocalArtifactPreflight,
    _ArtifactManifest,
    _ArtifactSet,
)


class ArtifactProvisioningError(RuntimeError):
    pass


@dataclass(frozen=True)
class ArtifactDownloadRequest:
    source: str
    revision: str
    path: str


@dataclass(frozen=True)
class ArtifactProvisioningResult:
    provisioned_sets: int
    reused_sets: int


class ArtifactTransport(Protocol):
    def fetch(self, request: ArtifactDownloadRequest, destination: Path) -> None: ...


class PinnedArtifactTransport:
    _HF_SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
    _HF_REVISION = re.compile(r"[0-9a-f]{40}")

    def __init__(self, cache_root: Path) -> None:
        self.cache_root = cache_root

    def fetch(self, request: ArtifactDownloadRequest, destination: Path) -> None:
        if request.source == "rapidocr":
            self._copy_rapidocr(request, destination)
            return
        if (
            self._HF_SOURCE.fullmatch(request.source) is None
            or self._HF_REVISION.fullmatch(request.revision) is None
        ):
            raise ArtifactProvisioningError("artifact source pin is invalid")
        try:
            from huggingface_hub import hf_hub_download

            downloaded = Path(
                hf_hub_download(
                    repo_id=request.source,
                    filename=request.path,
                    revision=request.revision,
                    cache_dir=self.cache_root / "huggingface",
                )
            )
        except Exception as exc:
            raise ArtifactProvisioningError("pinned artifact download failed") from exc
        try:
            resolved = downloaded.resolve(strict=True)
            resolved.relative_to(self.cache_root.resolve(strict=True))
        except (OSError, ValueError) as exc:
            raise ArtifactProvisioningError(
                "downloaded artifact escaped the isolated cache"
            ) from exc
        self._copy_regular_file(resolved, destination)

    @staticmethod
    def _copy_rapidocr(
        request: ArtifactDownloadRequest,
        destination: Path,
    ) -> None:
        try:
            installed_version = metadata.version("rapidocr")
            package_spec = util.find_spec("rapidocr")
            if (
                installed_version != request.revision
                or package_spec is None
                or not package_spec.submodule_search_locations
            ):
                raise ArtifactProvisioningError("RapidOCR package pin is unavailable")
            package_root = Path(next(iter(package_spec.submodule_search_locations)))
            source = package_root / "models" / Path(*PurePosixPath(request.path).parts)
        except ArtifactProvisioningError:
            raise
        except Exception as exc:
            raise ArtifactProvisioningError("RapidOCR package pin is unavailable") from exc
        PinnedArtifactTransport._copy_regular_file(source, destination)

    @staticmethod
    def _copy_regular_file(source: Path, destination: Path) -> None:
        try:
            source_mode = source.lstat().st_mode
            if source.is_symlink() or not stat.S_ISREG(source_mode):
                raise ArtifactProvisioningError("artifact source is not a regular file")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as source_file, destination.open("xb") as target:
                shutil.copyfileobj(source_file, target, length=1024 * 1024)
        except ArtifactProvisioningError:
            raise
        except Exception as exc:
            raise ArtifactProvisioningError("artifact copy failed") from exc


def _load_manifest(manifest_path: Path) -> _ArtifactManifest:
    try:
        return _ArtifactManifest.model_validate_json(
            manifest_path.read_text(encoding="utf-8")
        )
    except Exception as exc:
        raise ArtifactProvisioningError("artifact manifest is invalid") from exc


def _artifact_root(root: Path, artifact: _ArtifactSet) -> Path:
    if artifact.directory == ".":
        return root
    return root.joinpath(*PurePosixPath(artifact.directory).parts)


def _expected_paths(root: Path, artifact: _ArtifactSet) -> tuple[Path, ...]:
    artifact_root = _artifact_root(root, artifact)
    return tuple(
        artifact_root.joinpath(*PurePosixPath(relative_path).parts)
        for relative_path in artifact.files
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        mode = path.lstat().st_mode
        if path.is_symlink() or not stat.S_ISREG(mode):
            raise ArtifactProvisioningError("artifact is not a regular file")
        with path.open("rb") as artifact_file:
            while chunk := artifact_file.read(1024 * 1024):
                digest.update(chunk)
    except ArtifactProvisioningError:
        raise
    except Exception as exc:
        raise ArtifactProvisioningError("artifact is not a regular file") from exc
    return digest.hexdigest()


def _can_reuse(root: Path, artifact: _ArtifactSet) -> bool:
    expected_paths = _expected_paths(root, artifact)
    present = tuple(path.exists() or path.is_symlink() for path in expected_paths)
    if not any(present):
        return False
    if not all(present):
        raise ArtifactProvisioningError("existing artifact set is incomplete")
    artifact_root = _artifact_root(root, artifact)
    for relative_path, expected_digest in artifact.files.items():
        path = artifact_root.joinpath(*PurePosixPath(relative_path).parts)
        if _sha256(path) != expected_digest:
            raise ArtifactProvisioningError("existing artifact digest mismatch")
    return True


def _download_set(
    *,
    artifact: _ArtifactSet,
    staging_root: Path,
    transport: ArtifactTransport,
) -> None:
    artifact_root = _artifact_root(staging_root, artifact)
    for relative_path, expected_digest in artifact.files.items():
        destination = artifact_root.joinpath(*PurePosixPath(relative_path).parts)
        request = ArtifactDownloadRequest(
            source=artifact.source,
            revision=artifact.revision,
            path=relative_path,
        )
        transport.fetch(request, destination)
        if _sha256(destination) != expected_digest:
            raise ArtifactProvisioningError("downloaded artifact digest mismatch")


def _publish_set(
    *,
    artifact: _ArtifactSet,
    staging_root: Path,
    destination_root: Path,
) -> None:
    staged_artifact_root = _artifact_root(staging_root, artifact)
    if artifact.directory != ".":
        destination = _artifact_root(destination_root, artifact)
        if destination.exists() or destination.is_symlink():
            raise ArtifactProvisioningError("artifact destination appeared during publish")
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged_artifact_root, destination)
        return

    for relative_path in artifact.files:
        relative = PurePosixPath(relative_path)
        source = staged_artifact_root.joinpath(*relative.parts)
        destination = destination_root.joinpath(*relative.parts)
        if destination.exists() or destination.is_symlink():
            raise ArtifactProvisioningError("artifact destination appeared during publish")
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, destination)


def provision_normalizer_artifacts(
    *,
    manifest_path: Path,
    tokenizer_root: Path,
    docling_artifacts_root: Path,
    transport: ArtifactTransport | None = None,
) -> ArtifactProvisioningResult:
    manifest = _load_manifest(manifest_path)
    tokenizer_root.mkdir(parents=True, exist_ok=True)
    docling_artifacts_root.mkdir(parents=True, exist_ok=True)
    artifact_sets = (
        (tokenizer_root, manifest.tokenizer),
        (docling_artifacts_root, manifest.layout),
        (docling_artifacts_root, manifest.tableformer),
        (docling_artifacts_root, manifest.rapidocr),
    )
    reuse = tuple(_can_reuse(root, artifact) for root, artifact in artifact_sets)
    if all(reuse):
        LocalArtifactPreflight(
            manifest_path=manifest_path,
            tokenizer_root=tokenizer_root,
            docling_artifacts_root=docling_artifacts_root,
            dependency_probe=lambda _module: True,
        ).verify(PDF_MEDIA_TYPE, ocr_enabled=True)
        return ArtifactProvisioningResult(provisioned_sets=0, reused_sets=len(reuse))

    staging_name = f".aibox-staging-{uuid4().hex}"
    tokenizer_staging = tokenizer_root / staging_name
    docling_staging = docling_artifacts_root / staging_name
    tokenizer_staging.mkdir(mode=0o700)
    docling_staging.mkdir(mode=0o700)

    try:
        if transport is None:
            with tempfile.TemporaryDirectory(prefix="aibox-artifact-cache-") as cache:
                active_transport: ArtifactTransport = PinnedArtifactTransport(Path(cache))
                for index, (root, artifact) in enumerate(artifact_sets):
                    if not reuse[index]:
                        staging = tokenizer_staging if root == tokenizer_root else docling_staging
                        _download_set(
                            artifact=artifact,
                            staging_root=staging,
                            transport=active_transport,
                        )
        else:
            for index, (root, artifact) in enumerate(artifact_sets):
                if not reuse[index]:
                    staging = tokenizer_staging if root == tokenizer_root else docling_staging
                    _download_set(
                        artifact=artifact,
                        staging_root=staging,
                        transport=transport,
                    )

        for index, (root, artifact) in enumerate(artifact_sets):
            if not reuse[index]:
                staging = tokenizer_staging if root == tokenizer_root else docling_staging
                _publish_set(
                    artifact=artifact,
                    staging_root=staging,
                    destination_root=root,
                )
    except ArtifactProvisioningError:
        raise
    except Exception as exc:
        raise ArtifactProvisioningError("artifact publish failed") from exc
    finally:
        shutil.rmtree(tokenizer_staging, ignore_errors=True)
        shutil.rmtree(docling_staging, ignore_errors=True)

    try:
        LocalArtifactPreflight(
            manifest_path=manifest_path,
            tokenizer_root=tokenizer_root,
            docling_artifacts_root=docling_artifacts_root,
            dependency_probe=lambda _module: True,
        ).verify(PDF_MEDIA_TYPE, ocr_enabled=True)
    except Exception as exc:
        raise ArtifactProvisioningError("provisioned artifact verification failed") from exc
    return ArtifactProvisioningResult(
        provisioned_sets=sum(not reused for reused in reuse),
        reused_sets=sum(reuse),
    )


def main() -> None:
    manifest_path = Path(
        os.environ.get(
            "NORMALIZER_ARTIFACT_MANIFEST",
            "/opt/aibox-normalizer/normalizer-artifacts.json",
        )
    )
    tokenizer_root = Path(
        os.environ.get(
            "NORMALIZER_TOKENIZER_ROOT",
            "/opt/aibox-normalizer/tokenizer",
        )
    )
    docling_artifacts_root = Path(
        os.environ.get(
            "DOCLING_ARTIFACTS_ROOT",
            "/opt/aibox-normalizer/docling",
        )
    )
    try:
        result = provision_normalizer_artifacts(
            manifest_path=manifest_path,
            tokenizer_root=tokenizer_root,
            docling_artifacts_root=docling_artifacts_root,
        )
    except ArtifactProvisioningError as exc:
        print(f"Normalizer artifact provisioning failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(
        "Normalizer artifact provisioning: PASS "
        f"provisioned_sets={result.provisioned_sets} reused_sets={result.reused_sets}"
    )


if __name__ == "__main__":
    main()
