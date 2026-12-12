from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

# mk-backend/app/config.py -> mk-backend -> repo root (sibling of
# scraper-service/ and sftp/) - computed from this file's location rather
# than assuming a particular process working directory, since uvicorn's
# cwd depends on how it's launched (see host-app-ngrok.sh).
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    db_host: str = "localhost"
    db_port: int = 1433  # Azure SQL / SQL Server default (was 5432 under Postgres)
    db_user: str = "sa"
    db_password: str = ""
    db_name: str = "montkailash_db"

    cors_origins: str = "http://localhost:3000"

    # Off by default (local/dev/the ngrok-tunnelled demo all run this way -
    # see host-app-ngrok.sh). A real deployment behind HTTPS should set
    # IS_PRODUCTION=true so cookies that carry it (see routers/cart.py's
    # guest cart token) get the Secure flag - not defaulted on, since some
    # browsers refuse to set a Secure cookie at all over a plain http://
    # connection, which would silently break guest-cart persistence in
    # local dev.
    is_production: bool = False

    # Signed bearer tokens for both customer + staff auth (see
    # app/security.py's create_access_token/decode_access_token). No
    # default on the secret - fail closed rather than silently signing
    # tokens with a well-known value if it's ever left unset.
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    jwt_ttl_minutes: int = 120  # 2-hour auto-logout, both customer + staff

    # The OAuth "Web application" client's Client ID from Google Cloud
    # Console (Google Auth Platform > Clients) - used as the verification
    # audience in routers/auth.py's POST /auth/google, same ID the
    # frontend's Sign in with Google button and the mobile app's
    # google_sign_in serverClientId both use, so one backend check covers
    # every platform (see that endpoint's docstring). Not a secret - it's
    # safe to ship to client-side JS/the mobile app, only the matching
    # client *secret* (never needed for this ID-token flow) would be.
    # Left unset by default, same "missing config visible" rule as
    # sendgrid_api_key/smtp_host above.
    google_client_id: str = ""

    # Scraping controls (see app/scraping.py, routers/admin_scraping.py) -
    # mk-scraper (formerly named scraper-service - some comments/README
    # references still use the old name) is a standalone HTTP service (its
    # own process, possibly a separate host entirely - see mk-scraper/
    # README.md's "Running as an HTTP service"), called over HTTP rather
    # than subprocessed in-tree. scraper_api_key must match mk-scraper's
    # own SCRAPER_API_KEY exactly - every request carries it as
    # `Authorization: Bearer <key>`.
    scraper_base_url: str = "http://localhost:8020"
    scraper_api_key: str = ""
    scraper_poll_interval_seconds: float = 5.0
    scraper_job_timeout_seconds: int = 1800  # mirrors the old SUBPROCESS_TIMEOUT_SECONDS

    # Unrelated to mk-scraper despite the name overlap - only
    # app/postal_import.py reads from this (a one-time postal-code CSV
    # import), still local to mk-backend's own filesystem.
    sftp_dir: str = str(_REPO_ROOT / "sftp")

    # Email delivery for the password-reset OTP (see app/email_utils.py,
    # routers/auth.py's request_password_reset). Two ways to actually send:
    # SendGrid's HTTP API (preferred - checked first, no local outbound-SMTP
    # port dependency) if sendgrid_api_key is set, else a generic SMTP relay
    # if smtp_host is set. Neither set -> email_utils.send_email logs the
    # OTP to the backend console instead of sending anything, so local dev
    # keeps working without real credentials (see docs/TEST_ACCOUNTS.md's
    # "nothing here is faked" convention: this makes the missing config
    # visible, not silent).
    sendgrid_api_key: str = ""

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True

    # Shared by both delivery paths above.
    smtp_from_email: str = "no-reply@montkailash.local"

    # Brand-uploaded product photos (app/blob_storage.py, routers/
    # brand_products.py's upload_product_image) - same Azure account
    # family as the DB (see database_url below), a new container in it
    # rather than a second cloud provider. Unset by default: no Azure
    # Storage account exists for this yet (unlike OCS's own product photos,
    # which are already hosted on OCS's Azure Blob Storage/CDN - this app
    # has only ever linked to those, never hosted a file itself). Left
    # unset rather than defaulted, same "missing config should be visible"
    # rule as sendgrid_api_key/smtp_host above - blob_storage.py raises a
    # clear error instead of silently failing an upload.
    azure_storage_connection_string: str = ""
    azure_storage_container: str = "brand-product-images"

    # Live delivery tracking's routed-ETA lookup (app/directions.py, Google
    # Directions API) - unset by default, same "missing config stays
    # visible" rule as above. A genuine secret: never sent to a client,
    # unlike google_client_id (an OAuth client ID, not a secret).
    google_maps_api_key: str = ""

    # Real Web Push for the brand portal's notification bell (app/push.py)
    # - a self-generated VAPID key pair, not a third-party account (unlike
    # azure_storage_connection_string above). Generate with:
    #   python3 -c "from py_vapid import Vapid02; import base64; v = Vapid02(); v.generate_keys(); ..."
    # (see .env.example's fuller comment for the exact snippet). The
    # public key also needs to reach the frontend as
    # NEXT_PUBLIC_VAPID_PUBLIC_KEY - same value, two places, since the
    # browser needs it to call pushManager.subscribe() and the backend
    # needs the matching private key to sign each push. Left unset by
    # default, same "missing config visible" rule as the others above -
    # app/push.py no-ops (logs, doesn't crash) rather than failing the
    # underlying approve/reject/suspend action a push send rides along
    # with.
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    # Required by the Web Push protocol (RFC 8292) - a contact a push
    # service operator (Chrome/Firefox/...) can reach if this server's
    # pushes need to be throttled/blocked. Must be a mailto: or https: URI.
    vapid_subject: str = "mailto:staff@montkailash.ca"
    # FCM push to the driver app (new delivery offers) - app/fcm.py. The
    # raw contents of a Firebase service account JSON key (Firebase
    # Console -> Project settings -> Service accounts -> Generate new
    # private key), not a file path - same "secret lives in .env, never
    # committed" convention as azure_storage_connection_string above, just
    # a JSON blob instead of a single string. Empty by default; app/fcm.py
    # logs and no-ops rather than crashing, same rule as every other
    # optional-integration setting here.
    firebase_service_account_json: str = ""

    @property
    def database_url(self) -> URL:
        # URL.create() (not f-string interpolation) so a password containing
        # @/:/ or other URL-special characters doesn't break parsing or the
        # driver=... query param riding inside the same connection string.
        # Encrypt=yes is mandatory for Azure SQL; TrustServerCertificate=no
        # since Azure's cert chain is publicly trusted (unlike a self-signed
        # on-prem SQL Server, where that would need to flip to yes).
        return URL.create(
            "mssql+pyodbc",
            username=self.db_user,
            password=self.db_password,
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
            query={
                "driver": "ODBC Driver 18 for SQL Server",
                "Encrypt": "yes",
                "TrustServerCertificate": "no",
                "Connection Timeout": "30",
            },
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
