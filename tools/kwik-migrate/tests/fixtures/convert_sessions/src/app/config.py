from kwik.settings import BaseKwikSettings


class Settings(BaseKwikSettings):
    ARCHIVE_URL: str = ""
    REPORTS_URL: str = ""


settings = Settings()
