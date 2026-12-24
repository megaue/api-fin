"""Pagamentos de DARF do IR: vencimento, leitura do comprovante em PDF e gravação. Requer sql/018.

Do comprovante só saem período, código, valores e data. Nome, CPF, conta e autenticação não são extraídos nem registrados
em log; o PDF, se anexado, fica no banco.
"""
import base64
import binascii
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import HTTPException
from psycopg import errors as pgerr
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from .nota_corretagem import _NUM, FERIADOS_FIXOS, NotaError, _data, _dec, _paginas

CODIGO = 6015  # ganhos líquidos em bolsa, pessoa física
MAX_PDF = 700 * 1024  # em base64 fica abaixo de 1 MB, limite do ingress
SEM_TABELA = "banco desatualizado: aplicar sql/018 (pagamentos de DARF)"
_ZERO = Decimal(0)


def _pascoa(ano: int) -> date:
    a, b, c = ano % 19, ano // 100, ano % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    r = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * r) // 451
    n = h + r - 7 * m + 114
    return date(ano, n // 31, n % 31 + 1)


def vencimento(mes: str) -> date:
    """Último dia útil bancário do mês seguinte ao da apuração (IN RFB 1585/2015). 31/12 não tem banco."""
    ano, m = int(mes[:4]), int(mes[5:])
    d = date(ano + (m + 2 > 12), (m + 1) % 12 + 1, 1) - timedelta(days=1)
    moveis = {_pascoa(d.year) + timedelta(days=x) for x in (-48, -47, -2, 60)}  # carnaval, Sexta-Feira Santa, Corpus Christi
    while d.weekday() > 4 or (d.month, d.day) in FERIADOS_FIXOS or d in moveis:
        d -= timedelta(days=1)
    return d


class ComprovanteIn(BaseModel):
    pdf_base64: str = Field(min_length=1, max_length=MAX_PDF * 4 // 3 + 4)

    def pdf(self) -> bytes:
        return _pdf(self.pdf_base64)


class PagamentoIn(BaseModel):
    competencia: str = Field(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")
    data_pagamento: date
    principal: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    multa: Decimal = Field(default=_ZERO, ge=0, max_digits=12, decimal_places=2)
    juros: Decimal = Field(default=_ZERO, ge=0, max_digits=12, decimal_places=2)
    pdf_base64: str | None = Field(default=None, max_length=MAX_PDF * 4 // 3 + 4)


def _pdf(b64: str) -> bytes:
    try:
        pdf = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "arquivo inválido")
    if b"%PDF-" not in pdf[:1024]:
        raise HTTPException(422, "o comprovante precisa ser um PDF")
    return pdf


_VALOR = rf"\s*(?:R\$)?\s*({_NUM})"
_DIA = r"\s*(\d{2}/\d{2}/\d{4})"
_CAMPOS = {
    "periodo": re.compile(r"Per[ií]odo de apura[çc][ãa]o:?" + _DIA, re.I),
    "codigo": re.compile(r"C[óo]digo da receita:?\s*(\d{4})\b", re.I),
    "principal": re.compile(r"Valor do principal:?" + _VALOR, re.I),
    "multa": re.compile(r"Valor da multa:?" + _VALOR, re.I),
    "juros": re.compile(r"Valor dos juros(?: e/ou encargos)?(?: DL[- ]1\.?025/69)?:?" + _VALOR, re.I),
    "total": re.compile(r"Valor total:?" + _VALOR, re.I),
    "pagamento": re.compile(r"Data (?:e hora )?do pagamento:?" + _DIA, re.I),
}


def ler_comprovante(texto: str) -> dict:
    """Campos do comprovante de DARF (leiaute do Santander). Levanta NotaError se algo essencial faltar ou não fechar."""
    v = {k: (m.group(1) if (m := r.search(texto)) else None) for k, r in _CAMPOS.items()}
    if not (v["periodo"] and v["principal"] and v["pagamento"]):
        raise NotaError("não reconheci este comprovante: preencha os campos à mão")
    if v["codigo"] and int(v["codigo"]) != CODIGO:
        raise NotaError(f"este DARF é do código {v['codigo']}; o do imposto em bolsa é {CODIGO}")
    principal, multa, juros = (_dec(v[k]) if v[k] else _ZERO for k in ("principal", "multa", "juros"))
    if v["total"] and _dec(v["total"]) != principal + multa + juros:
        raise NotaError("a soma dos valores não bate com o total do comprovante: preencha os campos à mão")
    try:
        periodo, pago_em = _data(v["periodo"]), _data(v["pagamento"])
    except ValueError as e:
        raise NotaError("data inválida no comprovante: preencha os campos à mão") from e
    return {"competencia": f"{periodo:%Y-%m}", "data_pagamento": pago_em, "principal": principal, "multa": multa, "juros": juros}


def ler_pdf(req: ComprovanteIn) -> dict:
    try:
        return ler_comprovante("\n".join(t for t, _ in _paginas(req.pdf(), None)))
    except NotaError as e:
        raise HTTPException(422, str(e))


def listar(conn) -> list[dict]:
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT id, to_char(competencia, 'YYYY-MM') AS mes, data_pagamento, principal, multa, juros, "
                        "valor_calculado, comprovante IS NOT NULL AS tem_comprovante FROM cotacoes.darf_pagamento "
                        "WHERE codigo = %s ORDER BY competencia, data_pagamento, id", (CODIGO,))
            return cur.fetchall()
    except pgerr.UndefinedTable:  # banco ainda sem a sql/018: o IR continua abrindo
        conn.rollback()
        return []


def conferir(req: PagamentoIn, hoje: date) -> None:
    if req.data_pagamento > hoje:
        raise HTTPException(422, "a data do pagamento está no futuro")
    if f"{req.data_pagamento:%Y-%m}" <= req.competencia:
        raise HTTPException(422, "a DARF do mês só é paga a partir do mês seguinte: confira o mês e a data")


def registrar(conn, req: PagamentoIn, valor_calculado: Decimal) -> dict:
    pdf = _pdf(req.pdf_base64) if req.pdf_base64 else None
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("INSERT INTO cotacoes.darf_pagamento (competencia, codigo, data_pagamento, principal, multa, juros, "
                        "valor_calculado, comprovante) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                        (datetime.strptime(req.competencia, "%Y-%m").date(), CODIGO, req.data_pagamento, req.principal,
                         req.multa, req.juros, valor_calculado, pdf))
            return cur.fetchone()
    except pgerr.UndefinedTable:
        raise HTTPException(500, SEM_TABELA)  # 503 faria a tela pedir o token de novo
    except pgerr.UniqueViolation:
        raise HTTPException(409, "este pagamento já está registrado")


def excluir(conn, id_: int) -> None:
    if conn.execute("DELETE FROM cotacoes.darf_pagamento WHERE id = %s", (id_,)).rowcount == 0:
        raise HTTPException(404, "pagamento não encontrado")


def comprovante(conn, id_: int) -> bytes:
    r = conn.execute("SELECT comprovante FROM cotacoes.darf_pagamento WHERE id = %s", (id_,)).fetchone()
    if r is None or r[0] is None:
        raise HTTPException(404, "comprovante não encontrado")
    return bytes(r[0])
