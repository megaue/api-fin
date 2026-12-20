from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from psycopg import errors as pgerr
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, field_validator, model_validator

from .analises import autenticar
from .estrategias import TIPOS_ESTRATEGIA, conferir

router = APIRouter(prefix="/v1/opcoes", tags=["opcoes"], dependencies=[Depends(autenticar)])

Lado = Literal["Compra", "Venda"]
Tipo = Literal["PUT", "CALL"]
Desfecho = Literal["Recompra", "Venda", "Vencimento", "Exercício"]
TipoEstrategia = Literal[tuple(TIPOS_ESTRATEGIA)]
_SERIE = r"^[A-Za-z0-9]+$"


def _upper(v):
    return v.upper() if isinstance(v, str) else v


# ---------- operacao_opcao ----------
class OperacaoOpcaoIn(BaseModel):
    lado: Lado = "Venda"
    data_abertura: date
    data_desfecho: date | None = None
    serie: str = Field(pattern=_SERIE, max_length=30)
    tipo: Tipo
    regime: Literal["Comum", "Day trade"] = "Comum"
    desfecho: Desfecho | None = None
    quantidade: Decimal = Field(gt=0)
    premio_unitario: Decimal = Field(ge=0)
    preco_encerramento_unitario: Decimal | None = Field(default=None, ge=0)
    strike: Decimal | None = Field(default=None, ge=0)
    taxas_totais: Decimal | None = Field(default=None, ge=0)
    custo_fiscal_acoes: Decimal | None = None
    ativo_objeto: str | None = Field(default=None, pattern=_SERIE, max_length=20)

    _up = field_validator("serie", "tipo", "ativo_objeto", mode="before")(_upper)

    @model_validator(mode="after")
    def _regras(self):
        if (self.desfecho is None) != (self.data_desfecho is None):
            raise ValueError("desfecho e data_desfecho devem ser informados juntos (ou ambos ausentes)")
        if self.data_desfecho and self.data_desfecho < self.data_abertura:
            raise ValueError("data_desfecho deve ser >= data_abertura")
        if self.desfecho == "Recompra" and self.lado != "Venda":
            raise ValueError("'Recompra' só vale para lado 'Venda'")
        if self.desfecho == "Venda" and self.lado != "Compra":
            raise ValueError("desfecho 'Venda' só vale para lado 'Compra'")
        return self


_COLS_OP = ("lado, data_abertura, data_desfecho, serie, tipo, regime, desfecho, quantidade, premio_unitario, "
            "preco_encerramento_unitario, strike, taxas_totais, custo_fiscal_acoes")
_COLS_INS = _COLS_OP + ", ativo_objeto, ativo_objeto_origem"


@router.post("/operacoes", status_code=201,
             responses={409: {"description": "Operação já cadastrada (lado, data_abertura, serie, tipo, regime, quantidade)"}})
def criar_operacao(req: OperacaoOpcaoIn, request: Request):
    valores = [getattr(req, c.strip()) for c in _COLS_OP.split(",")]
    try:
        with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            objeto, origem = req.ativo_objeto, "informado" if req.ativo_objeto else None
            if objeto is None:  # padrão por raiz (PETR -> PETR4), se cadastrado
                cur.execute("SELECT ativo_objeto FROM cotacoes.raiz_ativo WHERE raiz = %s", (req.serie[:4],))
                r = cur.fetchone()
                objeto, origem = (r["ativo_objeto"], "padrao") if r else (None, None)
            if objeto is not None:
                cur.execute("SELECT 1 FROM cotacoes.ativo WHERE codigo = %s AND strike IS NULL",
                            (objeto,))
                if cur.fetchone() is None:
                    if origem == "informado":
                        raise HTTPException(422, f"ativo_objeto '{objeto}' não cadastrado em cotacoes.ativo como ativo-objeto")
                    objeto, origem = None, None  # padrão ainda sem cadastro: segue sem vínculo
            valores += [objeto, origem]
            marcas = ", ".join(["%s"] * len(valores))
            cur.execute(
                f"INSERT INTO cotacoes.operacao_opcao ({_COLS_INS}) VALUES ({marcas}) RETURNING id", valores)
            id_ = cur.fetchone()["id"]
    except pgerr.UniqueViolation:
        raise HTTPException(409, "operação já cadastrada para este lote")
    # a leitura vem da view (resultado calculado); pode usar o pool de leitura após o commit
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.vw_operacao_opcao WHERE id = %s", (id_,))
        return cur.fetchone()


@router.get("/operacoes")
def listar_operacoes(
    request: Request,
    serie: Annotated[str | None, Query(pattern=_SERIE)] = None,
    lado: Lado | None = None,
    tipo: Tipo | None = None,
    desfecho: Desfecho | None = None,
    em_aberto: bool | None = None,
    conferencia: Literal["OK", "Em aberto", "Revisar dados"] | None = None,
    abertura_de: date | None = None,
    abertura_ate: date | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    where, args = [], []
    for sql, v in (("serie = %s", serie.upper() if serie else None), ("lado = %s", lado), ("tipo = %s", tipo),
                   ("desfecho = %s", desfecho), ("conferencia = %s", conferencia),
                   ("data_abertura >= %s", abertura_de), ("data_abertura <= %s", abertura_ate)):
        if v is not None:
            where.append(sql)
            args.append(v)
    if em_aberto is not None:
        where.append("desfecho IS NULL" if em_aberto else "desfecho IS NOT NULL")
    cond = f"WHERE {' AND '.join(where)}" if where else ""
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT count(*) AS n FROM cotacoes.vw_operacao_opcao {cond}", args)
        total = cur.fetchone()["n"]
        cur.execute(
            f"SELECT * FROM cotacoes.vw_operacao_opcao {cond} ORDER BY data_abertura DESC, id DESC LIMIT %s OFFSET %s",
            [*args, limit, offset])
        itens = cur.fetchall()
    return {"total": total, "limit": limit, "offset": offset, "itens": itens}


# ---------- estrategia_opcao ----------
class PernaIn(BaseModel):
    lado: Lado
    tipo: Tipo
    serie: str = Field(pattern=_SERIE, max_length=30)
    strike: Decimal = Field(ge=0)
    quantidade: Decimal = Field(gt=0)
    premio_unitario: Decimal = Field(ge=0)

    _up = field_validator("serie", "tipo", mode="before")(_upper)


class EstrategiaOpcaoIn(BaseModel):
    nome: str = Field(min_length=1, max_length=200)
    ativo_objeto: str = Field(min_length=1, max_length=20)
    corretora: str | None = None
    conta: str | None = None
    data_entrada: date
    vencimento: date
    status_ordem: str | None = None
    efetivo_corretora: Decimal | None = None
    preco_medio: Decimal | None = None
    resultado_aberto: Decimal | None = None
    credito_alvo_unitario: Decimal | None = None
    pop: Decimal | None = Field(default=None, ge=0, le=1)
    observacoes: str | None = None
    # montagem manual: com tipo, as pernas são conferidas (estrutura, strikes, séries, quantidades) antes de gravar
    tipo_estrategia: TipoEstrategia | None = None
    pernas: list[PernaIn] = Field(min_length=1)

    _up = field_validator("ativo_objeto", mode="before")(_upper)

    @model_validator(mode="after")
    def _regras(self):
        if self.vencimento < self.data_entrada:
            raise ValueError("vencimento deve ser >= data_entrada")
        chaves = [(p.lado, p.tipo, p.serie) for p in self.pernas]
        if len(chaves) != len(set(chaves)):
            raise ValueError("perna duplicada (lado, tipo, serie)")
        return self


_COLS_EST = ("nome, ativo_objeto, corretora, conta, data_entrada, vencimento, status_ordem, "
             "efetivo_corretora, preco_medio, resultado_aberto, credito_alvo_unitario, pop, observacoes")
_COLS_PERNA_VIEW = ("operacao_opcao_id, lado, tipo, serie, strike, qtd_planejada, premio_indicativo, "
                    "qtd_executada, preco_executado")


def _pernas_de(cur, ids: list[int]) -> dict[int, list[dict]]:
    cur.execute(
        "SELECT estrategia_id, " + _COLS_PERNA_VIEW + " FROM cotacoes.vw_estrategia_opcao_perna "
        "WHERE estrategia_id = ANY(%s) ORDER BY estrategia_id, operacao_opcao_id", (ids,))
    por: dict[int, list[dict]] = {}
    for r in cur.fetchall():
        por.setdefault(r.pop("estrategia_id"), []).append(r)
    return por


@router.post("/estrategias", status_code=201,
             responses={409: {"description": "Estratégia ou perna já cadastrada"},
                        422: {"description": "ativo_objeto inexistente ou dados inválidos"}})
def criar_estrategia(req: EstrategiaOpcaoIn, request: Request):
    """Cria a estratégia composta de uma vez: cabeçalho + uma linha em operacao_opcao por perna.
    Com `tipo_estrategia`, só grava se a conferência (`/estrategias/validar`) não apontar erro."""
    cols = _COLS_EST + (", tipo" if req.tipo_estrategia else "")
    valores = [getattr(req, c.strip()) for c in _COLS_EST.split(",")] + (
        [req.tipo_estrategia] if req.tipo_estrategia else [])
    marcas = ", ".join(["%s"] * len(valores))
    try:
        with request.app.state.write_pool.connection() as conn:
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                if req.tipo_estrategia:
                    c = conferir_no_banco(cur, req)
                    if not c["valida"]:
                        raise HTTPException(422, "Estratégia montada incorretamente: " + "; ".join(c["erros"]))
                cur.execute(
                    f"INSERT INTO cotacoes.estrategia_opcao ({cols}) VALUES ({marcas}) RETURNING id", valores)
                id_ = cur.fetchone()["id"]
                for p in req.pernas:
                    cur.execute(
                        "INSERT INTO cotacoes.operacao_opcao (lado, data_abertura, serie, tipo, regime, quantidade, "
                        "premio_unitario, strike, ativo_objeto, ativo_objeto_origem, estrategia_id) "
                        "VALUES (%s, %s, %s, %s, 'Comum', %s, %s, %s, %s, 'informado', %s)",
                        (p.lado, req.data_entrada, p.serie, p.tipo, p.quantidade, p.premio_unitario, p.strike,
                         req.ativo_objeto, id_))
    except pgerr.UniqueViolation:
        raise HTTPException(409, "estratégia (nome, ativo_objeto, data_entrada) ou perna já cadastrada")
    except pgerr.ForeignKeyViolation:
        raise HTTPException(422, f"ativo_objeto '{req.ativo_objeto}' não cadastrado como ativo-objeto")
    except pgerr.CheckViolation as e:
        raise HTTPException(422, f"dados violam regra do banco: {e.diag.constraint_name}")
    except pgerr.UndefinedColumn:
        raise HTTPException(503, "banco sem a coluna estrategia_opcao.tipo: aplicar sql/013_estrategia_tipo.sql")
    return _detalhe(request, id_)


def conferir_no_banco(cur, req: EstrategiaOpcaoIn) -> dict:
    """Conferência das pernas + strike/vencimento do cadastro das séries (cotacoes.ativo), quando houver."""
    cur.execute("SELECT codigo, vencimento, strike FROM cotacoes.ativo WHERE codigo = ANY(%s)",
                ([p.serie for p in req.pernas],))
    cadastro = {r["codigo"]: r for r in cur.fetchall()}
    return conferir(req.tipo_estrategia or "personalizada", req.pernas, req.vencimento, req.ativo_objeto, cadastro)


def validar_estrategia(req: EstrategiaOpcaoIn, request: Request) -> dict:
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return conferir_no_banco(cur, req)


@router.post("/estrategias/validar")
def validar(req: EstrategiaOpcaoIn, request: Request):
    """Confere a estratégia sem gravar: erros (impedem gravar), avisos e resumo (crédito/débito, ganho e risco
    máximos, equilíbrios). Sem `tipo_estrategia`, confere como personalizada."""
    return validar_estrategia(req, request)


def _detalhe(request: Request, id_: int) -> dict:
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.vw_estrategia_opcao WHERE id = %s", (id_,))
        e = cur.fetchone()
        if e is None:
            raise HTTPException(404, "estratégia não encontrada")
        e["perna_detalhe"] = _pernas_de(cur, [id_]).get(id_, [])
        cur.execute("SELECT * FROM cotacoes.vw_estrategia_resultado WHERE estrategia_id = %s", (id_,))
        e["resultado"] = cur.fetchone()
        return e


@router.get("/estrategias/{id_}/resultado", responses={404: {"description": "Estratégia não encontrada"}})
def resultado_estrategia(id_: int, request: Request):
    """Resultado realizado da estratégia (soma das pernas já encerradas). `parcial=true` enquanto houver perna em aberto."""
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.vw_estrategia_resultado WHERE estrategia_id = %s", (id_,))
        r = cur.fetchone()
        if r is None:
            raise HTTPException(404, "estratégia não encontrada")
        return r


@router.get("/estrategias")
def listar_estrategias(
    request: Request,
    situacao: str | None = None,
    ativo_objeto: str | None = None,
    nome: str | None = None,
    vencimento_de: date | None = None,
    vencimento_ate: date | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    where, args = [], []
    for sql, v in (("situacao = %s", situacao), ("ativo_objeto = %s", ativo_objeto.upper() if ativo_objeto else None),
                   ("nome ILIKE %s", f"%{nome}%" if nome else None),
                   ("vencimento >= %s", vencimento_de), ("vencimento <= %s", vencimento_ate)):
        if v is not None:
            where.append(sql)
            args.append(v)
    cond = f"WHERE {' AND '.join(where)}" if where else ""
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT count(*) AS n FROM cotacoes.vw_estrategia_opcao {cond}", args)
        total = cur.fetchone()["n"]
        cur.execute(
            f"SELECT * FROM cotacoes.vw_estrategia_opcao {cond} ORDER BY vencimento, id LIMIT %s OFFSET %s",
            [*args, limit, offset])
        itens = cur.fetchall()
        pernas = _pernas_de(cur, [i["id"] for i in itens]) if itens else {}
        for i in itens:
            i["perna_detalhe"] = pernas.get(i["id"], [])
    return {"total": total, "limit": limit, "offset": offset, "itens": itens}
