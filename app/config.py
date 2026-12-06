from functools import lru_cache

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "PVT Back Auth"
    app_env: str = "development"
    debug: bool = True
    api_prefix: str = "/api/v1"
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    trusted_hosts: str = "localhost,127.0.0.1,test,testserver"

    database_url: str = "postgresql+asyncpg://pvt:pvt@127.0.0.1:5432/pvt_auth"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    redis_url: str = "redis://127.0.0.1:6379/0"
    kafka_bootstrap_servers: str = "localhost:9092"
    kafka_enabled: bool = False
    kafka_topic_auth_events: str = "auth.events"

    jwt_secret: str = "change-me-in-production-use-long-random-string"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 14

    # Cookie-based refresh (HttpOnly). Access token still returned in JSON body.
    refresh_cookie_name: str = "pvt_refresh"
    cookie_secure: bool = False
    cookie_samesite: str = "lax"
    cookie_domain: str = ""

    password_min_length: int = 8
    otp_ttl_seconds: int = 600
    otp_max_attempts: int = 5
    otp_demo_mode: bool = True
    otp_demo_code: str = "123456"
    invite_token_ttl_seconds: int = 604800

    rate_limit_login_per_minute: int = 10
    rate_limit_otp_per_minute: int = 3

    # Optional short Redis cache for /me
    me_cache_ttl_seconds: int = 20

    seed_on_startup: bool = True
    # Require MFA for admin/owner logins once enabled on the account.
    mfa_issuer: str = "TebNote"

    # Nested local vtt clinical API (mounted under clinical_prefix).
    clinical_enabled: bool = True
    clinical_prefix: str = "/clinical"
    # Sync SQLAlchemy URL for clinical persistence (psycopg). Empty → in-memory (dev only).
    clinical_database_url: str = (
        "postgresql+psycopg://pvt:pvt@127.0.0.1:5432/pvt_clinical"
    )
    # SQLite path for transcript review store (relative to nested vtt/ unless absolute).
    clinical_review_db: str = "cloud-data/reviews.sqlite3"
    # Allow X-Tenant-ID / X-Actor-ID / X-Roles headers when DEBUG (local only).
    clinical_dev_auth: bool = False
    # Fail closed when clinical DB init fails (recommended outside pure local demos).
    clinical_require_database: bool = True
    # Process recordings via Redis worker (true) or inline HTTP (false).
    clinical_async_process: bool = True
    clinical_job_queue_name: str = "vtt:recording-jobs"
    # Object store: local | s3
    clinical_object_store: str = "local"
    clinical_s3_bucket: str = ""
    clinical_s3_region: str = "us-east-1"
    clinical_s3_endpoint_url: str = ""
    clinical_s3_access_key: str = ""
    clinical_s3_secret_key: str = ""
    # Malware scanner: synthetic | required | clamav
    clinical_malware_scanner: str = "synthetic"
    clinical_clamav_host: str = "127.0.0.1"
    clinical_clamav_port: int = 3310
    clinical_clamav_socket: str = ""
    # Delivery folder for local/network archive connector.
    clinical_delivery_root: str = "cloud-data/delivery"
    # Optional SMTP for document email connector.
    clinical_smtp_host: str = ""
    clinical_smtp_port: int = 587
    clinical_smtp_username: str = ""
    clinical_smtp_password: str = ""
    clinical_smtp_sender: str = ""
    clinical_smtp_use_tls: bool = True

    # --- sms.ir SMS ---
    sms_ir_api_key: str = ""
    # Required for OTP verify: numeric template id from sms.ir panel (ارسال سریع).
    sms_ir_otp_template_id: int | None = None
    # Placeholder name inside the OTP template (without #), usually Code.
    sms_ir_otp_parameter_name: str = "Code"
    # Fallback plain OTP text when using bulk (needs line number).
    sms_ir_otp_message_template: str = "TebNote code: {code}"
    # Dedicated/line number for bulk SMS (credentials, invites). Digits only.
    sms_ir_line_number: str = ""
    sms_ir_timeout_seconds: float = 15.0
    # SMS when admin creates a user. Password is optional (set later in Settings).
    sms_ir_credentials_message_template: str = (
        "Your TebNote account was created.\nSign in with your phone OTP. You can set a password later in Settings."
    )

    # --- ZarinPal subscription + signup payments (fill merchant id yourself) ---
    zarinpal_merchant_id: str = ""
    zarinpal_sandbox: bool = True
    zarinpal_callback_url: str = "http://127.0.0.1:8000/api/v1/subscriptions/zarinpal/callback"
    zarinpal_signup_callback_url: str = (
        "http://127.0.0.1:8000/api/v1/auth/signup/payment/zarinpal/callback"
    )
    zarinpal_currency: str = "IRR"  # IRR (rial) or IRT (toman)
    # Where ZarinPal redirects the browser after signup payment (front success page).
    zarinpal_signup_success_url: str = "http://127.0.0.1:3000/register/payment?paid=1"
    zarinpal_signup_failure_url: str = "http://127.0.0.1:3000/register/payment?paid=0"

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() in {"production", "prod"}

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def trusted_host_list(self) -> list[str]:
        return [item.strip() for item in self.trusted_hosts.split(",") if item.strip()]

    @property
    def sms_live(self) -> bool:
        """Live SMS when API key and a send path (OTP template or line) are set."""
        if not self.sms_ir_api_key.strip():
            return False
        if self.sms_ir_otp_template_id:
            return True
        return bool(str(self.sms_ir_line_number or "").strip())

    @property
    def zarinpal_live(self) -> bool:
        return bool(self.zarinpal_merchant_id.strip())

    @property
    def zarinpal_request_url(self) -> str:
        if self.zarinpal_sandbox or not self.zarinpal_live:
            return "https://sandbox.zarinpal.com/pg/v4/payment/request.json"
        return "https://payment.zarinpal.com/pg/v4/payment/request.json"

    @property
    def zarinpal_verify_url(self) -> str:
        if self.zarinpal_sandbox or not self.zarinpal_live:
            return "https://sandbox.zarinpal.com/pg/v4/payment/verify.json"
        return "https://payment.zarinpal.com/pg/v4/payment/verify.json"

    @property
    def zarinpal_startpay_base(self) -> str:
        if self.zarinpal_sandbox or not self.zarinpal_live:
            return "https://sandbox.zarinpal.com/pg/StartPay/"
        return "https://payment.zarinpal.com/pg/StartPay/"

    @property
    def allow_otp_demo(self) -> bool:
        """Local signup uses the fixed demo code until a real OTP template is live.

        Production never returns a demo code. A configured sms.ir template also
        disables it so real SMS codes are not leaked on screen.
        """
        if self.is_production or self.sms_live:
            return False
        return self.otp_demo_mode

    @property
    def effective_cookie_secure(self) -> bool:
        return self.cookie_secure or self.is_production

    @model_validator(mode="after")
    def harden_production(self) -> "Settings":
        if self.is_production:
            if len(self.jwt_secret) < 32 or self.jwt_secret.startswith("change-me"):
                raise ValueError(
                    "JWT_SECRET must be a long random string (>=32 chars) in production."
                )
            if self.debug:
                object.__setattr__(self, "debug", False)
            if "*" in self.cors_origins:
                raise ValueError("CORS_ORIGINS must not include '*' in production.")
            if self.otp_demo_mode:
                object.__setattr__(self, "otp_demo_mode", False)
            if self.access_token_expire_minutes > 30:
                object.__setattr__(self, "access_token_expire_minutes", 15)
            if self.password_min_length < 8:
                object.__setattr__(self, "password_min_length", 8)
        return self

    @field_validator("cookie_samesite")
    @classmethod
    def validate_samesite(cls, value: str) -> str:
        normalized = value.lower()
        if normalized not in {"lax", "strict", "none"}:
            raise ValueError("COOKIE_SAMESITE must be lax, strict, or none.")
        return normalized

    @field_validator("sms_ir_otp_template_id", mode="before")
    @classmethod
    def empty_template_id(cls, value: object) -> object:
        if value is None or value == "":
            return None
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
