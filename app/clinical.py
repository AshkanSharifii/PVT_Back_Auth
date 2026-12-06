"""Mount nested `vtt/` clinical + review + transcription APIs onto the auth process."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from fastapi import FastAPI

from app.config import Settings

logger = logging.getLogger(__name__)

VTT_ROOT = Path(__file__).resolve().parents[1] / "vtt"


def clinical_available() -> bool:
    return (VTT_ROOT / "vtt_platform" / "api.py").is_file()


_PDFA_FONT_HASHES = {
    "NotoNaskhArabic": "c9a039ce48a477243c1eb7d561b13de115cfd651d8a83fa42e2f4d63c2e11b00",
    "NotoSansArabic": "7ed3fe069312aceac454f17cf613a30f95271d6ed7ce58005ed4d016bd3823d7",
    "DejaVuSans": "7da195a74c55bef988d0d48f9508bd5d849425c1770dba5d7bfc6ce9ed848954",
}


def _default_pdfa_tools_root() -> Path:
    return Path(__file__).resolve().parents[1] / "tools" / "pdfa"


def _ensure_java_home() -> None:
    """veraPDF needs a real JDK; macOS /usr/bin/java is often only a stub."""
    if os.environ.get("JAVA_HOME"):
        return
    for candidate in (
        "/opt/homebrew/opt/openjdk@21",
        "/opt/homebrew/opt/openjdk",
        "/usr/local/opt/openjdk@21",
        "/usr/local/opt/openjdk",
    ):
        java_bin = Path(candidate) / "bin" / "java"
        if java_bin.is_file():
            os.environ["JAVA_HOME"] = candidate
            return


def _resolve_pdfa_env() -> tuple[str | None, str | None, str | None, str | None]:
    """Resolve PDF/A tool paths from env or local tools/pdfa bootstrap output."""
    tools = _default_pdfa_tools_root()
    _ensure_java_home()
    font_root = os.environ.get("VTT_APPROVED_FONT_DIR") or str(tools / "fonts")
    ghostscript = os.environ.get("VTT_GHOSTSCRIPT") or shutil_which_gs()
    verapdf = os.environ.get("VTT_VERAPDF")
    if not verapdf:
        candidate = tools / "verapdf" / "verapdf"
        if candidate.is_file():
            verapdf = str(candidate)
    icc_profile = os.environ.get("VTT_PDFA_ICC_PROFILE") or str(tools / "icc" / "srgb.icc")
    return font_root, ghostscript, verapdf, icc_profile


def shutil_which_gs() -> str | None:
    import shutil

    return shutil.which("gs") or shutil.which("gswin64c")


def _pdf_composer():
    from vtt_platform.pdf_service import (
        ApprovedFontRegistry,
        GhostscriptPdfa2bConverter,
        PdfComposer,
        VeraPdfValidator,
    )

    font_root, ghostscript, verapdf, icc_profile = _resolve_pdfa_env()
    fonts = Path(font_root) if font_root else None
    required_fonts = (
        fonts is not None
        and (fonts / "NotoNaskhArabic-Regular.ttf").is_file()
        and (fonts / "NotoSansArabic-Regular.ttf").is_file()
        and (fonts / "DejaVuSans.ttf").is_file()
    )
    if not all((required_fonts, ghostscript, verapdf, icc_profile)) or not Path(
        icc_profile or ""
    ).is_file():
        logger.warning(
            "PDF/A tools incomplete — using basic PdfComposer. "
            "Run: python scripts/bootstrap_pdfa_tools.py"
        )
        return PdfComposer()
    assert fonts is not None
    registry = ApprovedFontRegistry(
        {
            "NotoNaskhArabic": (
                fonts / "NotoNaskhArabic-Regular.ttf",
                _PDFA_FONT_HASHES["NotoNaskhArabic"],
            ),
            "NotoSansArabic": (
                fonts / "NotoSansArabic-Regular.ttf",
                _PDFA_FONT_HASHES["NotoSansArabic"],
            ),
            "DejaVuSans": (fonts / "DejaVuSans.ttf", _PDFA_FONT_HASHES["DejaVuSans"]),
        }
    )
    logger.info("PDF/A composer enabled (Ghostscript + veraPDF + approved fonts).")
    return PdfComposer(
        archival_validator=VeraPdfValidator(executable=verapdf),
        pdfa_converter=GhostscriptPdfa2bConverter(
            executable=ghostscript, icc_profile=icc_profile
        ),
        font_resolver=registry,
    )


def _normalize_clinical_url(url: str) -> str:
    """Clinical SQLAlchemy repo is sync; prefer psycopg over asyncpg."""
    value = url.strip()
    if value.startswith("postgresql+asyncpg://"):
        return "postgresql+psycopg://" + value.removeprefix("postgresql+asyncpg://")
    if value.startswith("postgres://"):
        return "postgresql+psycopg://" + value.removeprefix("postgres://")
    if value.startswith("postgresql://"):
        return "postgresql+psycopg://" + value.removeprefix("postgresql://")
    return value


# Mirrors vtt/migrations/versions/0001_regional_platform.py TENANT_TABLES.
_CLINICAL_TENANT_TABLES = (
    "patients",
    "encounters",
    "recordings",
    "templates",
    "documents",
    "routes",
    "patient_versions",
    "encounter_versions",
    "audit_events",
    "outbox_events",
    "idempotency_keys",
)


def ensure_clinical_schema(engine) -> None:
    """Create clinical tables and apply PostgreSQL RLS tenant policies."""
    from sqlalchemy import text
    from vtt_platform.database import create_schema_for_tests

    create_schema_for_tests(engine)
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        for table in _CLINICAL_TENANT_TABLES:
            conn.execute(text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))
            conn.execute(text(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY'))
            policy = f"{table}_tenant_isolation"
            exists = conn.execute(
                text(
                    "SELECT 1 FROM pg_policies "
                    "WHERE schemaname = current_schema() "
                    "AND tablename = :table AND policyname = :policy"
                ),
                {"table": table, "policy": policy},
            ).scalar()
            if exists:
                continue
            conn.execute(
                text(
                    f'CREATE POLICY "{policy}" ON "{table}" '
                    "USING (tenant_id = current_setting('app.tenant_id', true)) "
                    "WITH CHECK (tenant_id = current_setting('app.tenant_id', true))"
                )
            )
    logger.info("Clinical Postgres RLS policies ready.")


def build_clinical_app(settings: Settings) -> FastAPI | None:
    if not settings.clinical_enabled:
        logger.info("Clinical mount disabled (CLINICAL_ENABLED=false).")
        return None
    if not clinical_available():
        logger.warning("Clinical tree missing at %s — skipping mount.", VTT_ROOT)
        return None

    vtt_root = str(VTT_ROOT.resolve())
    if vtt_root not in sys.path:
        sys.path.insert(0, vtt_root)

    # Pull GapGPT / VTT tool env from nested checkout without overriding parent values.
    nested_env = VTT_ROOT / ".env"
    if nested_env.is_file():
        for line in nested_env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))

    # Always align clinical JWT verification with auth issuer (do not inherit a
    # mismatched JWT_SECRET from nested vtt/.env via setdefault).
    os.environ["PVT_AUTH_JWT_SECRET"] = settings.jwt_secret
    os.environ["JWT_SECRET"] = settings.jwt_secret
    os.environ["JWT_ALGORITHM"] = settings.jwt_algorithm
    if settings.clinical_database_url:
        os.environ.setdefault(
            "VTT_DATABASE_URL", _normalize_clinical_url(settings.clinical_database_url)
        )

    try:
        from milestone2_models.store import Store
        from vtt_platform.api import create_app
        from vtt_platform.audio_convert import FfmpegAudioConverter
        from vtt_platform.connectors import (
            EXTERNAL_ARCHIVE,
            FHIR,
            PRINT,
            SFTP,
            LocalFolderConnector,
            SmtpEmailConnector,
        )
        from vtt_platform.database import SqlAlchemyRepository, make_engine
        from vtt_platform.governance import GovernanceService
        from vtt_platform.pvt_auth import PvtAuthTokenVerifier
        from vtt_platform.queueing import InMemoryJobQueue, RedisJobQueue
        from vtt_platform.security import (
            ClamAVScanner,
            RequiredMalwareScanner,
            SyntheticOnlyScanner,
        )
        from vtt_platform.service import Platform
        from vtt_platform.storage import LocalObjectStore, S3ObjectStore
        from vtt_platform.workers import ExistingReviewPipelineAdapter, RecordingWorker
    except ImportError:
        logger.exception(
            "Clinical dependencies missing. Install with: pip install -r requirements-clinical.txt"
        )
        return None

    data_root = VTT_ROOT / "cloud-data"
    objects_root = data_root / "objects"
    evidence_root = data_root / "review-evidence"
    delivery_root = Path(settings.clinical_delivery_root)
    if not delivery_root.is_absolute():
        delivery_root = VTT_ROOT / delivery_root
    objects_root.mkdir(parents=True, exist_ok=True)
    evidence_root.mkdir(parents=True, exist_ok=True)
    delivery_root.mkdir(parents=True, exist_ok=True)

    repository = None
    db_url = _normalize_clinical_url(settings.clinical_database_url or "")
    if db_url:
        try:
            engine = make_engine(db_url)
            ensure_clinical_schema(engine)
            repository = SqlAlchemyRepository(engine)
            logger.info("Clinical Postgres repository ready.")
        except Exception:
            logger.exception("Clinical DB init failed (%s).", db_url)
            if settings.clinical_require_database or settings.is_production:
                raise
            logger.warning("Falling back to in-memory clinical repository.")
    else:
        if settings.clinical_require_database or settings.is_production:
            raise RuntimeError("CLINICAL_DATABASE_URL is required.")
        logger.warning(
            "CLINICAL_DATABASE_URL empty — clinical data is in-memory only for this process."
        )

    review_db = Path(settings.clinical_review_db).expanduser()
    if not review_db.is_absolute():
        review_db = VTT_ROOT / review_db
    review_db.parent.mkdir(parents=True, exist_ok=True)
    review_store = Store(review_db)

    object_store = LocalObjectStore(objects_root)
    if settings.clinical_object_store.lower() == "s3":
        if not settings.clinical_s3_bucket.strip():
            raise RuntimeError("CLINICAL_S3_BUCKET is required when CLINICAL_OBJECT_STORE=s3.")
        object_store = S3ObjectStore(
            bucket=settings.clinical_s3_bucket.strip(),
            region=settings.clinical_s3_region,
            endpoint_url=settings.clinical_s3_endpoint_url.strip() or None,
            access_key=settings.clinical_s3_access_key.strip() or None,
            secret_key=settings.clinical_s3_secret_key.strip() or None,
        )
        logger.info("Clinical object store: S3/MinIO bucket=%s", settings.clinical_s3_bucket)

    scanner_mode = settings.clinical_malware_scanner.lower().strip()
    if scanner_mode == "clamav":
        malware_scanner = ClamAVScanner(
            host=settings.clinical_clamav_host,
            port=settings.clinical_clamav_port,
            unix_socket=settings.clinical_clamav_socket.strip() or None,
        )
        logger.info("Clinical malware scanner: ClamAV")
    elif scanner_mode == "required":
        malware_scanner = RequiredMalwareScanner()
        logger.info("Clinical malware scanner: required (fail-closed)")
    else:
        malware_scanner = SyntheticOnlyScanner()
        if settings.is_production:
            logger.warning("Production using synthetic malware scanner — set CLINICAL_MALWARE_SCANNER=clamav.")

    # Retention + legal holds only (no KMS erase in this release).
    governance = GovernanceService(eraser=None)

    import shutil

    from vtt_platform.pdf_service import PdfInspector, PdfPlumberLayoutAdapter, TesseractOcrAdapter

    ocr = TesseractOcrAdapter() if shutil.which("tesseract") else None
    if ocr:
        logger.info("Clinical OCR: Tesseract enabled for scanned templates.")
    pdf_inspector = PdfInspector(ocr=ocr, layout=PdfPlumberLayoutAdapter())

    platform = Platform(
        repository=repository,
        object_store=object_store,
        pdf_inspector=pdf_inspector,
        pdf_composer=_pdf_composer(),
        malware_scanner=malware_scanner,
    )
    # Active: local folder (+ optional SMTP). Reserved: FHIR/SFTP/print/archive contracts.
    platform.connectors = {  # type: ignore[attr-defined]
        "local-folder": LocalFolderConnector(delivery_root, name="local-folder"),
        "external-archive": LocalFolderConnector(
            delivery_root / "archive", name="external archive"
        ),
        "fhir": FHIR,
        "sftp": SFTP,
        "print": PRINT,
        "reserved-external-archive": EXTERNAL_ARCHIVE,
    }
    if settings.clinical_smtp_host.strip() and settings.clinical_smtp_sender.strip():
        platform.connectors["encrypted-email"] = SmtpEmailConnector(
            host=settings.clinical_smtp_host.strip(),
            port=settings.clinical_smtp_port,
            username=settings.clinical_smtp_username,
            password=settings.clinical_smtp_password,
            sender=settings.clinical_smtp_sender.strip(),
            use_tls=settings.clinical_smtp_use_tls,
        )

    transcription = ExistingReviewPipelineAdapter(
        review_store,
        owner="regional-recording-worker",
        evidence_directory=evidence_root,
    )
    # Ensure worker owner account exists for Store FK.
    try:
        import secrets

        with review_store.connection() as db:
            exists = db.execute(
                "SELECT 1 FROM users WHERE id=?", ("regional-recording-worker",)
            ).fetchone()
        if not exists:
            review_store.create_user(
                "regional-recording-worker", secrets.token_urlsafe(24)
            )
    except Exception:
        logger.exception("Could not provision review worker owner account.")

    recording_worker = RecordingWorker(
        platform, FfmpegAudioConverter(), transcription
    )

    job_queue = None
    if settings.clinical_async_process:
        try:
            job_queue = RedisJobQueue(
                settings.redis_url, queue_name=settings.clinical_job_queue_name
            )
            job_queue.client.ping()
            logger.info("Clinical async process queue: %s", settings.clinical_job_queue_name)
        except Exception:
            logger.exception("Redis job queue unavailable — using in-memory queue.")
            job_queue = InMemoryJobQueue()

    verifier = PvtAuthTokenVerifier(
        jwt_secret=settings.jwt_secret,
        jwt_algorithm=settings.jwt_algorithm,
    )
    allow_dev = bool(settings.debug and settings.clinical_dev_auth)
    return create_app(
        platform,
        token_verifier=verifier,
        allow_development_auth=allow_dev,
        review_store=review_store,
        recording_worker=recording_worker,
        job_queue=job_queue,
        default_async_process=bool(settings.clinical_async_process and job_queue is not None),
        governance=governance,
    )


def mount_clinical(app: FastAPI, settings: Settings) -> bool:
    clinical = build_clinical_app(settings)
    if clinical is None:
        return False
    prefix = settings.clinical_prefix.rstrip("/") or "/clinical"
    app.mount(prefix, clinical)
    logger.info(
        "Clinical API mounted at %s (patients, recordings, reviews, documents).",
        prefix,
    )
    return True
