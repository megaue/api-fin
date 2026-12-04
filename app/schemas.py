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


class Book(BaseModel):
    """Melhor oferta de cada lado no momento da coleta. Campo ausente na coleta = null (zero é valor real)."""
    coletado_em: str = Field(description="Horário da coleta do book (= arquivo_salvo_em), ISO-8601 -03:00")
    oferta_compra: float | None = Field(None, description="Melhor preço de compra (bid), em R$ por unidade")
    oferta_venda: float | None = Field(None, description="Melhor preço de venda (ask), em R$ por unidade")
    volume_oferta_compra: int | None = Field(
        None, description="Quantidade no bid, em unidades do ativo (opção: múltiplo de lote_padrao)")
    volume_oferta_venda: int | None = Field(
        None, description="Quantidade no ask, em unidades do ativo (opção: múltiplo de lote_padrao)")


class Cotacao(BaseModel):
    codigo: str
    pregao: str | None
    intervalo_em: str
    arquivo_salvo_em: str = Field(description="Horário da coleta/gravação desta linha (também é o do book)")
    ultimo_negocio_em: str = Field(description="Horário do último NEGÓCIO (não é o horário do book)")
    ultimo: float
    negocios: int | None
    book: Book
    # gregas e volatilidade (null quando a coleta não trouxe; só opções)
    delta: float | None = Field(None, description="Variação do preço da opção por R$ 1 no objeto")
    gama: float | None = Field(None, description="Variação do delta por R$ 1 no objeto")
    theta: float | None = Field(None, description="Variação do preço em R$ por opção por dia (negativo = perde valor)")
    vega: float | None = Field(None, description="Variação do preço em R$ por opção para +1 ponto de volatilidade")
    rho: float | None = Field(None, description="Variação do preço em R$ por opção para +1 ponto de juros")
    vi_bid: float | None = Field(None, description="Volatilidade implícita do bid, fração anual (0.31 = 31%)")
    vi_ask: float | None = Field(None, description="Volatilidade implícita do ask, fração anual (0.34 = 34%)")
    vi_vh: float | None = Field(None, description="Volatilidade implícita vs. volatilidade histórica, fração")
    # dados da série (strike/vencimento vêm do cadastro do ativo)
    strike: float | None = None
    vencimento: str | None = Field(None, description="Data de vencimento, AAAA-MM-DD")
    dias_uteis_vencimento: int | None = None
    dias_corridos_vencimento: int | None = None
    lote_padrao: int | None = Field(None, description="Unidades por lote padrão")
    contratos_abertos: int | None = Field(None, description="Posições em aberto, em unidades do ativo")
    valor_intrinseco: float | None = Field(None, description="R$ por unidade; 0 é valor real (OTM)")
    valor_extrinseco: float | None = Field(None, description="R$ por unidade")
    black_scholes: float | None = Field(None, description="Preço teórico Black-Scholes, R$ por unidade")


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
