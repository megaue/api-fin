from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    api_token: str
    pool_max_size: int = 5  # o servidor aceita no máximo 20 conexões
    max_codigos: int = 200
    max_janela_dias: int = 31


settings = Settings()
