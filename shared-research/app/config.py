import os


class Settings:
    DATABASE_URL: str = os.getenv(
        "RESEARCH_DB_URL",
        "postgresql://research_user:research_pass@shared-postgres:5432/research_db",
    )
    SEARXNG_URL: str = os.getenv("SEARXNG_URL", "http://shared-searxng:8080")
    CORE_HUB_URL: str = os.getenv("CORE_HUB_URL", "http://core-hub:8080/v1")
    AES_KEY_SECRET: str = os.getenv("RESEARCH_AES_KEY", "change-me-research-aes-key-32bytes!")
    CALLBACK_HMAC_SECRET: str = os.getenv("RESEARCH_CALLBACK_SECRET", "change-me-callback-hmac-secret")
    BRAVE_API_KEY: str = os.getenv("BRAVE_SEARCH_API_KEY", "")
    CRAWL_CONCURRENCY: int = int(os.getenv("CRAWL_CONCURRENCY", "1"))
    AI_WRITER_CONCURRENCY: int = int(os.getenv("AI_WRITER_CONCURRENCY", "2"))
    SEARXNG_MIN_DELAY: float = float(os.getenv("SEARXNG_MIN_DELAY", "3.0"))
    SEARXNG_MAX_DELAY: float = float(os.getenv("SEARXNG_MAX_DELAY", "5.0"))
    MAX_HTML_BYTES: int = 2 * 1024 * 1024
    BLOOD_BROWSER_ENABLED: bool = os.getenv("BLOOD_BROWSER_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
    BLOOD_BROWSER_BIN: str = os.getenv("BLOOD_BROWSER_BIN", "blood-browser")
    BLOOD_BROWSER_TIMEOUT: float = float(os.getenv("BLOOD_BROWSER_TIMEOUT", "15.0"))


settings = Settings()
