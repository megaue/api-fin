from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    api_token: str
    painel_token: str = ""   # protege /painel (tela web); vazio = painel desativado
    pool_max_size: int = 5  # o servidor aceita no máximo 20 conexões
    max_codigos: int = 200
    max_janela_dias: int = 31
    liquidez_limite_minutos: int = 30      # sem negócio há mais que isso => sem_negocio_recente
    coleta_atraso_max_minutos: int = 15    # coleta do código atrás da ingestão global => coleta_parada
    # e-mail de aviso a cada análise nova, via API HTTP do SMTP Locaweb (desligado sem token)
    locaweb_api_token: str = ""
    locaweb_api_base_url: str = "https://api.smtplw.com.br/v1"
    locaweb_api_from_email: str = "no-reply@envios.megaue.com.br"
    locaweb_api_from_name: str = "Megaue Monitoramento"
    email_destino: str = "lucviery@gmail.com"


settings = Settings()
