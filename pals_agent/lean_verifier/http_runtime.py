"""Production entrypoint for the Agent-owned private mTLS Lean verifier."""

from __future__ import annotations

import logging
import os
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from uuid import UUID

import boto3  # type: ignore[import-untyped]

from pals_agent.lean import LeanVerifier, enable_orphan_reaping
from pals_agent.lean_environment import LakeEnvironmentCache, VerificationTiming
from pals_agent.lean_import_index import build_import_planning
from pals_agent.lean_profiles import (
    LibraryProfile,
    resolve_profile,
)
from pals_agent.lean_verifier.boundary import attest_http_runtime_boundary
from pals_agent.lean_verifier.http_server import (
    MAX_CONCURRENT_COMPILES,
    IsolatedVerifierHttpSettings,
    VerifierDeploymentBinding,
    create_server,
    pinned_recipe_admission_context,
)
from pals_agent.lean_verifier.proof_trace import build_proof_trace_extractor
from pals_agent.lean_verifier.tls_material import (
    Boto3SecretBinaryReader,
    MountedFileSecretBinaryReader,
    SecretBinaryReference,
    TlsMaterialError,
    VerifierServerTlsConfiguration,
    build_verifier_server_tls_material,
)

_LOGGER: Final = logging.getLogger("pals_agent.lean_verifier.http_runtime")
_PORT: Final = 18_117
_MAX_TIMEOUT_SECONDS: Final = 300.0
_SCRATCH_DIRECTORY: Final = Path("/run/pals-verifier-requests")
_SCRATCH_MAX_BYTES: Final = 64 * 1024 * 1024
_READY_MARKER: Final = _SCRATCH_DIRECTORY / "verifier-ready"
_MOUNTED_TLS_DIRECTORY: Final = Path("/run/pals-verifier-tls")
_LOCALSTACK_ACCESS_KEY_ID: Final = "test"
_LOCALSTACK_TEST_SECRET: Final = "test"
_LOCALSTACK_SECRETS_ENDPOINT: Final = "http://localstack:4566"
_ALLOWED_REFERENCE_ENVIRONMENT_NAMES: Final = frozenset(
    {
        # ECS task-role discovery references, not credential material. The
        # boundary still rejects every actual AWS key/token variable.
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_DEFAULT_REGION",
        "AWS_EXECUTION_ENV",
        "AWS_REGION",
        "PALS_AWS_REGION",
        "PALS_AWS_ENDPOINT_URL",
        "PALS_VERIFIER_SERVER_CERTIFICATE_SECRET_ARN",
        "PALS_VERIFIER_SERVER_CERTIFICATE_SECRET_VERSION_ID",
        "PALS_VERIFIER_SERVER_PRIVATE_KEY_SECRET_ARN",
        "PALS_VERIFIER_SERVER_PRIVATE_KEY_SECRET_VERSION_ID",
        "PALS_VERIFIER_CA_CERTIFICATE_SECRET_ARN",
        "PALS_VERIFIER_CA_CERTIFICATE_SECRET_VERSION_ID",
    }
)


@dataclass(frozen=True, slots=True)
class HttpVerifierRuntimeSettings:
    bind_host: str
    project_dir: Path
    timeout_seconds: float
    aws_region: str
    aws_endpoint_url: str | None
    tls_directory: Path | None
    binding: VerifierDeploymentBinding
    tls: VerifierServerTlsConfiguration
    reuse_lake_environment: bool = False
    max_concurrent_compiles: int = 1
    # One verifier process serves one profile; omission is the default profile.
    library_profile: LibraryProfile = field(default_factory=resolve_profile)
    # Opt-in import planning (``PALS_LEAN_IMPORT_PLAN=true``): the path of the import index and the
    # modules every plan also imports. ``None`` keeps verification over the source's own imports.
    import_plan_index: Path | None = None
    import_plan_base_modules: tuple[str, ...] = ()
    # Opt-in proof explanations; it also needs an image built with the translator.
    proof_trace_enabled: bool = False

    @classmethod
    def from_env(cls) -> HttpVerifierRuntimeSettings:
        timeout_seconds = _positive_float("PALS_LEAN_TIMEOUT_SECONDS", _MAX_TIMEOUT_SECONDS)
        if timeout_seconds != _MAX_TIMEOUT_SECONDS:
            raise ValueError("PALS_LEAN_TIMEOUT_SECONDS must equal 300")
        environment = _required("PALS_ENV")
        release_id = _uuid4(_required("PALS_RELEASE_ID"))
        tls_directory = _tls_directory(environment)
        return cls(
            bind_host=_required("PALS_VERIFIER_BIND_HOST"),
            project_dir=Path(_required("PALS_LEAN_PROJECT_DIR")),
            timeout_seconds=timeout_seconds,
            aws_region=_required("PALS_AWS_REGION"),
            aws_endpoint_url=_optional("PALS_AWS_ENDPOINT_URL"),
            tls_directory=tls_directory,
            reuse_lake_environment=_reuse_lake_environment(),
            max_concurrent_compiles=_max_concurrent_compiles(),
            library_profile=resolve_profile(
                _optional("PALS_LEAN_LIBRARY_PROFILE")
            ),
            import_plan_index=_import_plan_index(),
            import_plan_base_modules=_import_plan_base_modules(),
            proof_trace_enabled=_proof_trace_enabled(),
            binding=VerifierDeploymentBinding(
                release_id=release_id,
                deployment_binding_sha256=_required("PALS_VERIFIER_DEPLOYMENT_BINDING_SHA256"),
                verifier_image_digest=_required("PALS_VERIFIER_IMAGE_DIGEST"),
                verifier_toolchain_sha256=_required("PALS_VERIFIER_TOOLCHAIN_SHA256"),
            ),
            tls=VerifierServerTlsConfiguration(
                **_tls_references(release_id, tls_directory),
                server_name=_required("PALS_VERIFIER_SERVER_NAME"),
                environment=environment,
                ca_spki_sha256=_required("PALS_VERIFIER_CA_SPKI_SHA256"),
                reconciler_client_spki_sha256=_required("PALS_RECONCILER_CLIENT_SPKI_SHA256"),
                reconciler_client_spiffe_uri=_required("PALS_RECONCILER_CLIENT_SPIFFE_URI"),
            ),
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        settings = HttpVerifierRuntimeSettings.from_env()
        enable_orphan_reaping()
        flag = settings.library_profile.requires_flag
        if flag is not None and os.getenv(flag) != "true":
            raise ValueError(f"library profile {settings.library_profile.name} requires {flag}")
        # A non-default profile pins a toolchain; a workspace pinning another one must not serve.
        # The default profile keeps its historical, unchecked startup.
        if not settings.library_profile.is_default:
            settings.library_profile.validate_workspace(settings.project_dir)
        if not _SCRATCH_DIRECTORY.is_dir():
            raise ValueError("verifier request scratch tmpfs is unavailable")
        _clear_ready_marker(_READY_MARKER)
        attest_http_runtime_boundary(
            project_dir=settings.project_dir,
            scratch_dir=_SCRATCH_DIRECTORY,
            scratch_max_bytes=_SCRATCH_MAX_BYTES,
            allowed_reference_environment_names=_ALLOWED_REFERENCE_ENVIRONMENT_NAMES,
        )
        reader = _tls_reader(settings)
        material = build_verifier_server_tls_material(
            settings.tls,
            reader=reader,
        )
        # Only the proof-job verifier plans imports. The admission verifier keeps the literal
        # command its receipts attest.
        import_planning = (
            None
            if settings.import_plan_index is None
            else build_import_planning(
                settings.import_plan_index,
                settings.library_profile,
                settings.import_plan_base_modules,
            )
        )
        verifier = LeanVerifier(
            project_dir=settings.project_dir,
            timeout_seconds=settings.timeout_seconds,
            scratch_dir=_SCRATCH_DIRECTORY,
            lake_environment_cache=(
                LakeEnvironmentCache() if settings.reuse_lake_environment else None
            ),
            timing_observer=_log_verification_timing,
            library_profile=settings.library_profile,
            import_planning=import_planning,
        )
        _warm_lake_environment(verifier, enabled=settings.reuse_lake_environment)
        server = create_server(
            IsolatedVerifierHttpSettings(
                bind_host=settings.bind_host,
                binding=settings.binding,
                ssl_context=material.ssl_context,
                reconciler_client_spki_sha256=material.reconciler_client_spki_sha256,
                reconciler_client_spiffe_uri=material.reconciler_client_spiffe_uri,
                recipe_admission_context=pinned_recipe_admission_context(
                    project_dir=settings.project_dir,
                    verifier_sha256=settings.binding.verifier_toolchain_sha256,
                    library_profile=settings.library_profile.fingerprint_name,
                ),
                max_concurrent_compiles=settings.max_concurrent_compiles,
            ),
            verifier=verifier,
            proof_trace=(
                build_proof_trace_extractor(
                    project_dir=settings.project_dir,
                    scratch_dir=_SCRATCH_DIRECTORY,
                    library_profile=settings.library_profile.name,
                )
                if settings.proof_trace_enabled
                else None
            ),
            # Admission receipts bind the literal lake-env command. Keep that
            # contract even when proof-job compilation reuses setup.
            admission_verifier=LeanVerifier(
                project_dir=settings.project_dir,
                timeout_seconds=settings.timeout_seconds,
                scratch_dir=_SCRATCH_DIRECTORY,
                timing_observer=_log_verification_timing,
                literal_admission_command=True,
                library_profile=settings.library_profile,
            ),
        )
        # The marker is strictly local to the bounded tmpfs.  ECS observes it
        # through its container health check; no unauthenticated HTTP readiness
        # endpoint is introduced by deployment plumbing.
        _create_ready_marker(_READY_MARKER)
    except (TlsMaterialError, OSError, ValueError) as exc:
        _LOGGER.error("verifier startup failed: %s", type(exc).__name__)
        raise SystemExit(2) from None

    _LOGGER.info(
        "isolated verifier ready: transport=mtls-http port=%d release_id=%s compile_slots=%d "
        "library_profile=%s",
        _PORT,
        settings.binding.release_id,
        settings.max_concurrent_compiles,
        settings.library_profile.name,
    )
    try:
        server.serve_forever()
    finally:
        _clear_ready_marker(_READY_MARKER)
        server.server_close()


def _reuse_lake_environment() -> bool:
    value = os.getenv("PALS_LEAN_REUSE_LAKE_ENVIRONMENT", "false")
    if value not in {"true", "false"}:
        raise ValueError("PALS_LEAN_REUSE_LAKE_ENVIRONMENT must be true or false")
    return value == "true"


def _proof_trace_enabled() -> bool:
    value = os.getenv("PALS_VERIFIER_PROOF_TRACE_ENABLED", "false")
    if value not in {"true", "false"}:
        raise ValueError("PALS_VERIFIER_PROOF_TRACE_ENABLED must be true or false")
    return value == "true"


def _import_plan_index() -> Path | None:
    """Omission keeps import planning off; ``true`` additionally needs the index path."""
    value = os.getenv("PALS_LEAN_IMPORT_PLAN", "false")
    if value not in {"true", "false"}:
        raise ValueError("PALS_LEAN_IMPORT_PLAN must be true or false")
    if value == "false":
        return None
    index = _optional("PALS_LEAN_IMPORT_INDEX")
    if index is None or not Path(index).is_absolute():
        raise ValueError("PALS_LEAN_IMPORT_INDEX must be an absolute path")
    return Path(index)


def _import_plan_base_modules() -> tuple[str, ...]:
    value = _optional("PALS_LEAN_IMPORT_PLAN_BASE_MODULES")
    return () if value is None else tuple(part for part in value.split(",") if part)


def _warm_lake_environment(verifier: LeanVerifier, *, enabled: bool) -> None:
    """Resolve Lake's environment before readiness so the first request does not pay for it.

    A ``fallback`` is safe (requests run the original ``lake env lean``) but means the flag is
    not effective, so it is logged at warning level for the deployment check.
    """
    if not enabled:
        return
    status = verifier.warm_lake_environment()
    log = _LOGGER.info if status in {"miss", "hit"} else _LOGGER.warning
    log("lean_environment_reuse status=%s", status)


def _max_concurrent_compiles() -> int:
    """Omission preserves the single slot; anything unexpected refuses startup."""
    value = os.getenv("PALS_LEAN_MAX_CONCURRENT_COMPILES", "1")
    if not value.isascii() or not value.isdecimal() or str(int(value)) != value:
        raise ValueError("PALS_LEAN_MAX_CONCURRENT_COMPILES must be a canonical integer")
    parsed = int(value)
    if not 1 <= parsed <= MAX_CONCURRENT_COMPILES:
        raise ValueError("PALS_LEAN_MAX_CONCURRENT_COMPILES is outside its bound")
    return parsed


def _log_verification_timing(event: VerificationTiming) -> None:
    if event.import_plan is not None:
        _LOGGER.info(
            "lean_import_plan status=%s loaded_modules=%s elapsed_ms=%.3f",
            event.import_plan, event.import_plan_modules, event.elapsed_ms,
        )
        return
    _LOGGER.info(
        "lean_stage stage=%s elapsed_ms=%.3f environment_cache=%s",
        event.stage, event.elapsed_ms, event.cache_status or "none",
    )


def _create_ready_marker(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    os.close(descriptor)


def _clear_ready_marker(path: Path) -> None:
    with suppress(FileNotFoundError):
        path.unlink()


def _required(name: str) -> str:
    value = os.getenv(name)
    if value is None or not value or value.strip() != value:
        raise ValueError(f"{name} must be nonblank")
    return value


def _optional(name: str) -> str | None:
    value = os.getenv(name)
    if value is None:
        return None
    if not value or value.strip() != value:
        raise ValueError(f"{name} must be nonblank when configured")
    return value


def _positive_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite positive number") from exc
    if parsed <= 0 or not parsed < float("inf"):
        raise ValueError(f"{name} must be a finite positive number")
    return parsed


def _uuid4(value: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ValueError("PALS_RELEASE_ID must be UUIDv4") from exc
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("PALS_RELEASE_ID must be canonical UUIDv4")
    return parsed


def _reference(arn_name: str, version_name: str) -> SecretBinaryReference:
    return SecretBinaryReference(
        arn=_required(arn_name),
        version_id=_required(version_name),
    )


def _tls_directory(environment: str) -> Path | None:
    value = _optional("PALS_VERIFIER_TLS_DIRECTORY")
    if value is None:
        return None
    path = Path(value)
    if environment == "prod" and path != _MOUNTED_TLS_DIRECTORY:
        raise ValueError("production verifier TLS directory must use the admitted mount")
    secret_names = tuple(
        name
        for name in _ALLOWED_REFERENCE_ENVIRONMENT_NAMES
        if name.startswith("PALS_VERIFIER_") and "SECRET_" in name
    )
    if any(os.getenv(name) for name in secret_names):
        raise ValueError("mounted verifier TLS and Secrets Manager references are exclusive")
    return path


def _tls_references(
    release_id: UUID,
    directory: Path | None,
) -> dict[str, SecretBinaryReference]:
    if directory is None:
        return {
            "server_certificate": _reference(
                "PALS_VERIFIER_SERVER_CERTIFICATE_SECRET_ARN",
                "PALS_VERIFIER_SERVER_CERTIFICATE_SECRET_VERSION_ID",
            ),
            "server_private_key": _reference(
                "PALS_VERIFIER_SERVER_PRIVATE_KEY_SECRET_ARN",
                "PALS_VERIFIER_SERVER_PRIVATE_KEY_SECRET_VERSION_ID",
            ),
            "ca_certificate": _reference(
                "PALS_VERIFIER_CA_CERTIFICATE_SECRET_ARN",
                "PALS_VERIFIER_CA_CERTIFICATE_SECRET_VERSION_ID",
            ),
        }
    version = str(release_id)
    return {
        "server_certificate": SecretBinaryReference(
            arn="arn:pals:mounted-verifier-tls:server-certificate",
            version_id=version,
        ),
        "server_private_key": SecretBinaryReference(
            arn="arn:pals:mounted-verifier-tls:server-private-key",
            version_id=version,
        ),
        "ca_certificate": SecretBinaryReference(
            arn="arn:pals:mounted-verifier-tls:ca-certificate",
            version_id=version,
        ),
    }


def _tls_reader(settings: HttpVerifierRuntimeSettings) -> Any:
    directory = settings.tls_directory
    if directory is None:
        return Boto3SecretBinaryReader(_secrets_client(settings))
    return MountedFileSecretBinaryReader(
        {
            settings.tls.server_certificate: directory / "server-certificate.pem",
            settings.tls.server_private_key: directory / "server-private-key.pem",
            settings.tls.ca_certificate: directory / "ca-certificate.pem",
        }
    )


def _secrets_client(settings: HttpVerifierRuntimeSettings) -> Any:
    """Construct the sole Secrets Manager client without credential environment input.

    LocalStack accepts the public ``test`` signing identity.  Keeping that local-only identity in
    the client construction prevents a credential-shaped environment variable from entering the
    verifier process, which the runtime boundary deliberately rejects.  Dev and production use
    the ambient task role credential provider chain instead.
    """

    kwargs: dict[str, str] = {"region_name": settings.aws_region}
    if settings.aws_endpoint_url is not None:
        kwargs["endpoint_url"] = settings.aws_endpoint_url
    if settings.tls.environment == "local":
        if settings.aws_endpoint_url != _LOCALSTACK_SECRETS_ENDPOINT:
            raise ValueError("local verifier must use the exact LocalStack Secrets endpoint")
        kwargs.update(
            aws_access_key_id=_LOCALSTACK_ACCESS_KEY_ID,
            aws_secret_access_key=_LOCALSTACK_TEST_SECRET,
        )
    return boto3.client("secretsmanager", **kwargs)


if __name__ == "__main__":
    main()
