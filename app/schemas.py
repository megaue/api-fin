from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class Periodo(BaseModel):
    ultimos_minutos: int | None = Field(default=None, gt=0, le=60 * 24 * 31)
    inicio: datetime | None = None
    fim: datetime | None = None

    @field_validator("inicio", "fim")
    @classmethod
    def _exige_fuso(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("informe o fuso horário, ex.: 2026-12-02T16:10:00-03:00")
        return v

    @model_validator(mode="after")
    def _um_modo(self) -> "Periodo":
        relativo = self.ultimos_minutos is not None
        absoluto = self.inicio is not None or self.fim is not None
        if relativo == absoluto:
            raise ValueError("use 'ultimos_minutos' OU 'inicio' e 'fim'")
        if absoluto:
            if self.inicio is None or self.fim is None:
                raise ValueError("'inicio' e 'fim' são obrigatórios juntos")
            if self.fim < self.inicio:
                raise ValueError("'fim' deve ser >= 'inicio'")
        return self


class CotacaoRequest(BaseModel):
    codigos: list[str] = Field(min_length=1)
    periodo: Periodo

    @field_validator("codigos")
    @classmethod
    def _normaliza(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for c in v:
            c = c.strip().upper()
            if not c.isalnum() or not c.isascii():
                raise ValueError(f"código inválido: {c!r}")
            if c not in out:
                out.append(c)
        return out


class PeriodoResponse(BaseModel):
    inicio: str
    fim: str


class Cotacao(BaseModel):
    codigo: str
    pregao: str | None
    intervalo_em: str
    arquivo_salvo_em: str
    ultimo_negocio_em: str
    ultimo: float
    negocios: int | None
    book: None = None


class Liquidez(BaseModel):
    codigo: str
    ultimo_negocio_em: str | None
    ultima_coleta_em: str | None
    situacao: Literal["negociando", "sem_negocio_recente", "coleta_parada"]


class CotacaoResponse(BaseModel):
    periodo: PeriodoResponse
    cotacoes: list[Cotacao]
    sem_cotacao: list[str]
    ultima_coleta_geral_em: str | None = None
    liquidez: list[Liquidez] = []
