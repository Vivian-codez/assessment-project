"""Application configuration using Pydantic Settings v2.

Manages all environment variables for PostgreSQL, Redis, Celery, Qdrant,
Gemini GenAI, FERPA/GDPR encryption, and CORS settings.
"""

# Import typing utilities for complex type hints across settings models
from typing import List, Union, Optional
# Import json module to parse serialized JSON environment variables (such as CORS origins)
import json
# Import os module to resolve directory paths and read environment variables
import os
# Import sys module to detect active test runners in sys.modules
import sys
# Import AnyHttpUrl type and field_validator decorator from pydantic for custom validation
from pydantic import AnyHttpUrl, field_validator
# Graceful import handling for Pydantic v1 versus Pydantic v2 settings classes
try:
    # Attempt to import BaseSettings and SettingsConfigDict from pydantic_settings (Pydantic v2)
    from pydantic_settings import BaseSettings, SettingsConfigDict
# Fallback for environments using legacy Pydantic v1
except ImportError:
    # Import legacy BaseSettings from pydantic root
    from pydantic import BaseSettings
    # Define SettingsConfigDict as None to signal legacy configuration mode
    SettingsConfigDict = None  # type: ignore

# Compute absolute path to the backend directory hosting application files
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Construct absolute path to the .env file in the backend directory
_ENV_FILE_PATH = os.path.join(_BACKEND_DIR, ".env")
# Define tuple of env files to search in priority order
_ENV_FILES = (_ENV_FILE_PATH, ".env")


# Configuration class defining application environment variables and default values
class Settings(BaseSettings):
    # App Information
    # Deployment environment designation (development, staging, production)
    APP_ENV: str = "development"
    # Debug mode flag enabling detailed error traces and auto-reload
    DEBUG: bool = True
    # Human-readable title of the backend service displayed in OpenAPI docs
    PROJECT_NAME: str = "Verism AI Backend"
    # Root URL prefix for REST API version 1 endpoints
    API_V1_STR: str = "/api/v1"
    # Default network port number on which the ASGI web server listens
    PORT: int = 8000
    # Host network interface address to bind (0.0.0.0 binds to all available interfaces)
    HOST: str = "0.0.0.0"

    # Security & FERPA/GDPR Encryption
    # Cryptographic secret key used for signing JWT access tokens
    SECRET_KEY: str = "verism_super_secret_jwt_key_change_in_production_1234567890"
    # Optional alternative JWT secret key read from cloud environment variables
    JWT_SECRET: Optional[str] = None
    # Access token lifespan in minutes (default 7 days = 10080 minutes to avoid premature expiration during grading)
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 10080
    # Rotating refresh token lifespan in days
    REFRESH_TOKEN_EXPIRE_DAYS: int = 14
    # Security flag for httpOnly cookie (set to true over HTTPS in production)
    COOKIE_SECURE: bool = True if (os.getenv("RENDER") or os.getenv("COOKIE_SECURE", "").lower() in ("true", "1")) else False
    # SameSite attribute for session cookies (none for cross-origin HTTPS between Vercel and Render)
    COOKIE_SAMESITE: str = "none" if (os.getenv("RENDER") or os.getenv("COOKIE_SECURE", "").lower() in ("true", "1")) else "lax"
    # AES-256 / Fernet key used to encrypt student PII at rest for FERPA compliance
    FERPA_ENCRYPTION_KEY: str = "MbGUys4qem_FHtZy_5zx8bBSrxkTI2UWrjnhrFAHcyY="

    # Validator reconciling SECRET_KEY with JWT_SECRET if present in environment
    @field_validator("SECRET_KEY", mode="before")
    # Class method validator operating before field type conversion
    @classmethod
    def assemble_secret_key(cls, v: str) -> str:
        # Check if JWT_SECRET environment variable is explicitly set
        jwt_sec = os.getenv("JWT_SECRET")
        # If set, prioritize JWT_SECRET over default SECRET_KEY
        if jwt_sec:
            # Return custom JWT secret
            return jwt_sec
        # Otherwise return current value
        return v

    # CORS Origins
    # List of allowed origins for Cross-Origin Resource Sharing (CORS)
    BACKEND_CORS_ORIGINS: Union[List[str], str] = [
        # Local Vite development server on port 3000
        "http://localhost:3000",
        # Local Vite development server on port 5173
        "http://localhost:5173",
        # Loopback IP address on port 3000
        "http://127.0.0.1:3000",
        # Loopback IP address on port 5173
        "http://127.0.0.1:5173",
        # Alternate frontend port 8080
        "http://localhost:8080",
        # Production Vercel deployment URL
        "https://assessment-project-o64i.vercel.app",
        # Current active Vercel deployment URL
        "https://assessment-project-jycg.vercel.app",
    ]

    # Validator parsing JSON arrays or comma-separated strings into a Python list
    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    # Class method validator for CORS origins
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        # Handle string representation of CORS origins
        if isinstance(v, str):
            # Check if string is formatted as a JSON array
            if v.startswith("[") and v.endswith("]"):
                # Attempt to parse JSON array
                try:
                    # Deserialize JSON string to list of origins
                    return json.loads(v)
                # Catch JSON syntax error
                except Exception:
                    # Fall through to comma-separated parsing
                    pass
            # Split comma-separated string and strip whitespace
            return [i.strip() for i in v.split(",") if i.strip()]
        # Return existing list unchanged
        elif isinstance(v, list):
            # Return list of origins
            return v
        # Default fallback allowing all origins
        return ["*"]

    # Supabase Layer – Managed PostgreSQL and Cloud Project Metadata
    # Boolean toggle determining whether Supabase cloud integration is active
    USE_SUPABASE: bool = True
    # Supabase project URL endpoint
    SUPABASE_URL: str = os.getenv("SUPABASE_URL", "https://uljtqfbkxsqzmboilwvw.supabase.co").strip()
    # Supabase anonymous public client key
    SUPABASE_KEY: str = (os.getenv("SUPABASE_KEY") or os.getenv("SUPABASE_PUBLISHABLE_KEY") or "sb_publishable_g9AjaKnVX5oGdCZF-4MIFg_1BNjVB6Q").strip()
    # Supabase privileged service role secret key
    SUPABASE_SERVICE_ROLE_KEY: str = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_SECRET_KEY") or "").strip()

    # Managed PostgreSQL Database via SQLAlchemy 2.x
    # Canonical fallback Supabase PostgreSQL connection string URI
    _SUPABASE_POSTGRES_FALLBACK: str = (
        "postgresql://postgres.uljtqfbkxsqzmboilwvw:Nainasaini%40252007@aws-1-ap-south-1.pooler.supabase.com:5432/postgres?sslmode=require"
    )

    # Database connection string URI (defaults to environment variable with valid Supabase fallback)
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        _SUPABASE_POSTGRES_FALLBACK
    )
    # Optional connection pooler transaction mode URL
    DATABASE_POOLER_TRANSACTION_URL: str = os.getenv(
        "DATABASE_POOLER_TRANSACTION_URL",
        "postgresql://postgres.uljtqfbkxsqzmboilwvw:Nainasaini%40252007@aws-1-ap-south-1.pooler.supabase.com:6543/postgres?sslmode=require"
    )
    # PostgreSQL host hostname
    POSTGRES_SERVER: str = os.getenv("POSTGRES_SERVER", "aws-1-ap-south-1.pooler.supabase.com")
    # PostgreSQL TCP port number
    POSTGRES_PORT: int = int(os.getenv("POSTGRES_PORT", "5432"))
    # PostgreSQL authentication username
    POSTGRES_USER: str = os.getenv("POSTGRES_USER", "postgres.uljtqfbkxsqzmboilwvw")
    # PostgreSQL authentication password
    POSTGRES_PASSWORD: str = os.getenv("POSTGRES_PASSWORD", "Nainasaini@252007")
    # Target database name inside PostgreSQL
    POSTGRES_DB: str = os.getenv("POSTGRES_DB", "postgres")

    # Validator ensuring DATABASE_URL uses PostgreSQL in non-test environments and sanitizes stale SQLite values
    @field_validator("DATABASE_URL", mode="before")
    # Class method validator operating before field type conversion
    @classmethod
    def assemble_database_url(cls, v: Optional[str]) -> str:
        """Sanitize and validate the database connection string.

        If an empty string or a stale SQLite URI is supplied in non-test mode
        (such as unconfigured Render dashboard settings), automatically redirect to
        the managed Supabase PostgreSQL connection pooler to prevent downtime.

        Args:
            v (Optional[str]): Raw DATABASE_URL string from environment or configuration.

        Returns:
            str: Validated and sanitized database connection URL.

        Raises:
            None: Gracefully falls back rather than throwing uncaught exceptions.

        Side Effects:
            Reads APP_ENV environment variable to determine execution context.

        Example:
            >>> Settings.assemble_database_url("sqlite:///verism.db")
            'postgresql://postgres.uljtqfbkxsqzmboilwvw:...'
        """
        # Resolve target database URL string or empty string
        target = (v or "").strip()
        # Fallback Supabase managed PostgreSQL URL
        fallback_pg = (
            "postgresql://postgres.uljtqfbkxsqzmboilwvw:Nainasaini%40252007@aws-1-ap-south-1.pooler.supabase.com:5432/postgres?sslmode=require"
        )
        # If target is completely blank or empty, supply fallback PostgreSQL URL
        if not target:
            # Return canonical fallback URL
            return fallback_pg
        # Read the current application environment setting
        app_env = os.getenv("APP_ENV", "development").lower()
        # Check if pytest is actively running or if test environment is configured
        is_test_run = (
            app_env == "test"
            or "PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules
        )
        # If SQLite is passed while not in test mode (e.g. from a legacy Render variable)
        if target.startswith("sqlite") and not is_test_run:
            # Override with the valid Supabase PostgreSQL URL
            return fallback_pg
        # Return provided target URL
        return target

    # Database Connection Pool & Resilience Settings
    DB_POOL_SIZE: int = int(os.getenv("DB_POOL_SIZE", "10"))
    DB_MAX_OVERFLOW: int = int(os.getenv("DB_MAX_OVERFLOW", "15"))
    DB_POOL_RECYCLE: int = int(os.getenv("DB_POOL_RECYCLE", "1800"))  # 30 minutes / 1800s to avoid idle termination
    DB_POOL_TIMEOUT: int = int(os.getenv("DB_POOL_TIMEOUT", "30"))  # Connection checkout timeout in seconds
    DB_CONNECT_TIMEOUT: int = int(os.getenv("DB_CONNECT_TIMEOUT", "10"))  # Socket connect timeout in seconds
    DB_POOL_PRE_PING: bool = True  # Test-on-borrow (e.g. SELECT 1)
    # TCP Keep-Alive connect args
    DB_KEEPALIVES: int = int(os.getenv("DB_KEEPALIVES", "1"))
    DB_KEEPALIVES_IDLE: int = int(os.getenv("DB_KEEPALIVES_IDLE", "30"))
    DB_KEEPALIVES_INTERVAL: int = int(os.getenv("DB_KEEPALIVES_INTERVAL", "10"))
    DB_KEEPALIVES_COUNT: int = int(os.getenv("DB_KEEPALIVES_COUNT", "5"))

    # S3 / MinIO Object Storage Adapter
    MINIO_ENDPOINT: str = os.getenv("MINIO_ENDPOINT", "localhost:9000")
    MINIO_ROOT_USER: str = os.getenv("MINIO_ROOT_USER", "verism_minio_admin")
    MINIO_ROOT_PASSWORD: str = os.getenv("MINIO_ROOT_PASSWORD", "verism_minio_super_secret_password_2026")
    MINIO_BUCKET: str = os.getenv("MINIO_BUCKET", "verism-submissions")
    MINIO_USE_SSL: bool = os.getenv("MINIO_USE_SSL", "false").lower() in ("true", "1")

    # Local File Storage fallback
    # Local filesystem directory path for storing temporary extracted files
    UPLOADS_DIR: str = os.getenv("UPLOADS_DIR", "./uploads")

    # Redis & Celery
    # Redis server hostname for task broker and caching
    REDIS_HOST: str = "localhost"
    # Redis TCP port number
    REDIS_PORT: int = 6379
    # Redis connection URL string
    REDIS_URL: str = "redis://localhost:6379/0"
    # Celery task queue broker connection URL
    CELERY_BROKER_URL: str = "redis://localhost:6379/0"
    # Celery task execution result backend URL
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/0"

    # Qdrant Vector DB (Embedded in-memory mode by default)
    # Qdrant vector database server hostname
    QDRANT_HOST: str = "localhost"
    # Qdrant vector database TCP port number
    QDRANT_PORT: int = 6333
    # Qdrant service URL (:memory: enables embedded in-memory mode)
    QDRANT_URL: str = ":memory:"
    # Optional API key for hosted Qdrant Cloud clusters
    QDRANT_API_KEY: str = ""
    # Target vector collection name storing document embeddings
    QDRANT_COLLECTION_NAME: str = "verism_submissions"

    # Google GenAI (Gemini 3.5 Flash-Lite / Interactions API)
    # API key for Google Gemini GenAI services (supports fallback to GOOGLE_API_KEY)
    GEMINI_API_KEY: str = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip().strip('"').strip("'")
    # Default LLM model identifier for grading and feedback evaluation
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "models/gemini-3.5-flash-lite")
    # Strong LLM model identifier for low-confidence re-evaluations
    GEMINI_MODEL_STRONG: str = os.getenv("GEMINI_MODEL_STRONG", "models/gemini-3.5-flash-lite")
    # Interactions API thinking level ('low', 'medium', 'high')
    GEMINI_THINKING_LEVEL: str = os.getenv("GEMINI_THINKING_LEVEL", "medium")
    # Opt-in Google Search grounding flag (disabled by default for Free Tier 429 avoidance)
    ENABLE_WEB_SEARCH_GROUNDING: bool = os.getenv("ENABLE_WEB_SEARCH_GROUNDING", "false").strip().lower() in ("true", "1", "yes")
    # Delay in seconds between sequential batch requests to stay within Free Tier RPM limits
    GEMINI_REQUEST_DELAY_SECONDS: float = float(os.getenv("GEMINI_REQUEST_DELAY_SECONDS", "3.0"))
    # Default text embedding model identifier for vector indexing
    GEMINI_EMBEDDING_MODEL: str = "gemini-embedding-001"

    @field_validator("GEMINI_API_KEY", mode="before")
    @classmethod
    def clean_gemini_api_key(cls, v: Optional[str]) -> str:
        """Strip whitespace/quotes from GEMINI_API_KEY and fall back to GOOGLE_API_KEY."""
        raw = v or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
        return str(raw).strip().strip('"').strip("'")

    # Search and Web Integrity Providers (Optional)
    SERPER_API_KEY: Optional[str] = None
    BRAVE_API_KEY: Optional[str] = None
    COPYLEAKS_API_KEY: Optional[str] = None

    # Evaluation Thresholds
    # Default percentage threshold flagging peer-to-peer collision matches (70%)
    DEFAULT_SIMILARITY_THRESHOLD: float = 70.0
    # Default probability threshold triggering the AI-content indicator flag (65%)
    AI_CONTENT_INDICATOR_THRESHOLD: float = 65.0

    # Check if Pydantic v2 SettingsConfigDict is available
    if SettingsConfigDict is not None:
        # Configure model settings via Pydantic v2 SettingsConfigDict
        model_config = SettingsConfigDict(
            # Specify env files to search
            env_file=_ENV_FILES,
            # Specify UTF-8 encoding for .env files
            env_file_encoding="utf-8",
            # Enforce case sensitivity for environment variable keys
            case_sensitive=True,
            # Ignore extra unexpected environment variables without raising errors
            extra="ignore",
        )
    # Fallback configuration for Pydantic v1
    else:
        # Inner Config class for Pydantic v1 configuration
        class Config:
            # Specify env files to search
            env_file = _ENV_FILES
            # Enforce case sensitivity
            case_sensitive = True
            # Ignore extra environment variables
            extra = "ignore"


# Instantiate and export the global application settings singleton
settings = Settings()
