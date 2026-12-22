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


def inserir_operacao(cur, req: OperacaoOpcaoIn) -> int:
    """Grava a operação na transação de quem chama. Levanta UniqueViolation se o lote já existir."""
    valores = [getattr(req, c.strip()) for c in _COLS_OP.split(",")]
    objeto, origem = req.ativo_objeto, "informado" if req.ativo_objeto else None
    if objeto is None:  # padrão por raiz (PETR -> PETR4), se cadastrado
        cur.execute("SELECT ativo_objeto FROM cotacoes.raiz_ativo WHERE raiz = %s", (req.serie[:4],))
        r = cur.fetchone()
        objeto, origem = (r["ativo_objeto"], "padrao") if r else (None, None)
    if objeto is not None:
        cur.execute("SELECT 1 FROM cotacoes.ativo WHERE codigo = %s AND strike IS NULL", (objeto,))
        if cur.fetchone() is None:
            if origem == "informado":
                raise HTTPException(422, f"ativo_objeto '{objeto}' não cadastrado em cotacoes.ativo como ativo-objeto")
            objeto, origem = None, None  # padrão ainda sem cadastro: segue sem vínculo
    valores += [objeto, origem]
    marcas = ", ".join(["%s"] * len(valores))
    cur.execute(f"INSERT INTO cotacoes.operacao_opcao ({_COLS_INS}) VALUES ({marcas}) RETURNING id", valores)
    return cur.fetchone()["id"]


@router.post("/operacoes", status_code=201,
             responses={409: {"description": "Operação já cadastrada (lado, data_abertura, serie, tipo, regime, quantidade)"}})
def criar_operacao(req: OperacaoOpcaoIn, request: Request):
    try:
        with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            id_ = inserir_operacao(cur, req)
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


# ---------- montar estratégia a partir de lançamentos que já existem ----------
class VincularIn(BaseModel):
    tipo_estrategia: TipoEstrategia
    operacao_ids: list[int] = Field(min_length=1, max_length=12)
    nome: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _regras(self):
        if len(set(self.operacao_ids)) != len(self.operacao_ids):
            raise ValueError("lançamento repetido na seleção")
        return self


SQL_LANCAMENTOS = """
SELECT o.id, o.lado, o.tipo, o.serie, o.strike AS strike_lancamento, a.strike AS strike_cadastro,
       coalesce(o.strike, a.strike) AS strike, o.quantidade, o.premio_unitario, o.data_abertura, o.regime,
       o.ativo_objeto, a.vencimento, o.estrategia_id, g.nome AS estrategia_nome, o.desfecho, o.lote_origem_id,
       EXISTS (SELECT 1 FROM cotacoes.operacao_opcao c WHERE c.lote_origem_id = o.id) AS saida_parcial
FROM cotacoes.operacao_opcao o
LEFT JOIN cotacoes.ativo a ON a.codigo = o.serie
LEFT JOIN cotacoes.estrategia_opcao g ON g.id = o.estrategia_id
"""
_ELEGIVEL = ("o.desfecho IS NULL AND o.estrategia_id IS NULL AND o.lote_origem_id IS NULL "
             "AND NOT EXISTS (SELECT 1 FROM cotacoes.operacao_opcao c WHERE c.lote_origem_id = o.id)")


def lancamentos_elegiveis(cur) -> list[dict]:
    """Lançamentos de opção em aberto, fora de estratégia e sem saída parcial: podem virar perna."""
    cur.execute(SQL_LANCAMENTOS + f" WHERE {_ELEGIVEL} ORDER BY a.vencimento NULLS LAST, o.serie, o.id")
    return cur.fetchall()


def conferir_lancamentos(cur, req: VincularIn, travar: bool = False) -> dict:
    """Confere a montagem com os lançamentos escolhidos (mesma regra de `estrategias.conferir`) e monta o
    cabeçalho: ativo-objeto dos lançamentos, data = abertura mais antiga, vencimento = cadastro das séries."""
    cur.execute(SQL_LANCAMENTOS + " WHERE o.id = ANY(%s) ORDER BY o.id" + (" FOR UPDATE OF o" if travar else ""),
                (req.operacao_ids,))
    rows = cur.fetchall()
    erros: list[str] = []
    avisos: list[str] = []
    faltam = set(req.operacao_ids) - {r["id"] for r in rows}
    if faltam:
        erros.append(f"lançamento(s) não encontrado(s): {', '.join(map(str, sorted(faltam)))}")
    for r in rows:
        nome = f"{r['serie']} (#{r['id']})"
        if r["desfecho"] is not None:
            erros.append(f"{nome} já foi encerrado ({r['desfecho']})")
        elif r["estrategia_id"] is not None:
            erros.append(f"{nome} já pertence à estratégia {r['estrategia_nome']}")
        elif r["lote_origem_id"] is not None:
            erros.append(f"{nome} é a parte encerrada de outro lote")
        elif r["saida_parcial"]:
            erros.append(f"{nome} já teve saída parcial; não dá para usar como perna")
        if r["strike"] is None:
            erros.append(f"{nome} está sem strike (nem no lançamento nem no cadastro da série)")
    estrito = req.tipo_estrategia != "personalizada"
    vencs = sorted({r["vencimento"] for r in rows if r["vencimento"] is not None})
    vencimento = vencs[-1] if vencs else None
    if not vencs and rows:
        erros.append("nenhuma das séries tem vencimento no cadastro de ativos")
    elif len(vencs) > 1:
        msg = "os lançamentos têm vencimentos diferentes: " + ", ".join(f"{v:%d/%m/%Y}" for v in vencs)
        (erros if estrito else avisos).append(msg)
    sem_venc = [r["serie"] for r in rows if r["vencimento"] is None]
    if sem_venc and vencs:
        avisos.append(f"série(s) sem vencimento no cadastro: {', '.join(sem_venc)}")
    objetos = {r["ativo_objeto"] for r in rows if r["ativo_objeto"]}
    ativo = next(iter(objetos)) if len(objetos) == 1 else None
    if len(objetos) > 1:
        erros.append("os lançamentos estão ligados a ativos-objeto diferentes: " + ", ".join(sorted(objetos)))
    if ativo is None and not erros and rows:
        cur.execute("SELECT ativo_objeto FROM cotacoes.raiz_ativo WHERE raiz = %s", (rows[0]["serie"][:4],))
        r0 = cur.fetchone()
        ativo = r0["ativo_objeto"] if r0 else None
        if ativo is None:
            erros.append("lançamentos sem ativo-objeto: vincule o ativo na aba Exposição e tente de novo")
    resumo = None
    if not erros:
        for r in rows:
            if None not in (r["strike_lancamento"], r["strike_cadastro"]) and r["strike_lancamento"] != r["strike_cadastro"]:
                erros.append(f"{r['serie']} (#{r['id']}): strike do lançamento {r['strike_lancamento']:f} "
                             f"diferente do cadastro da série {r['strike_cadastro']:f}")
        c = conferir(req.tipo_estrategia, rows, vencimento, ativo)
        erros += c["erros"]
        avisos += c["avisos"]
        resumo = c["resumo"]
    data = min((r["data_abertura"] for r in rows), default=None)
    nome = (req.nome or "").strip() or f"{TIPOS_ESTRATEGIA[req.tipo_estrategia]} {ativo or ''}".strip()
    return {"valida": not erros, "erros": erros, "avisos": avisos, "resumo": resumo,
            "estrategia": {"nome": nome, "tipo_estrategia": req.tipo_estrategia, "ativo_objeto": ativo,
                           "data_entrada": data, "vencimento": vencimento},
            "pernas": [{k: r[k] for k in ("id", "lado", "tipo", "serie", "strike", "quantidade", "premio_unitario",
                                          "data_abertura", "vencimento")} for r in rows]}


def validar_vinculo(req: VincularIn, request: Request) -> dict:
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return conferir_lancamentos(cur, req)


def vincular_estrategia(req: VincularIn, request: Request) -> dict:
    """Cria o cabeçalho e liga os lançamentos a ele (operacao_opcao.estrategia_id). Nada é gravado se a
    conferência apontar erro."""
    try:
        with request.app.state.write_pool.connection() as conn:
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                c = conferir_lancamentos(cur, req, travar=True)
                if not c["valida"]:
                    raise HTTPException(422, "Estratégia montada incorretamente: " + "; ".join(c["erros"]))
                e = c["estrategia"]
                cur.execute("INSERT INTO cotacoes.estrategia_opcao (nome, ativo_objeto, data_entrada, vencimento, tipo) "
                            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                            (e["nome"], e["ativo_objeto"], e["data_entrada"], e["vencimento"], e["tipo_estrategia"]))
                id_ = cur.fetchone()["id"]
                cur.execute("UPDATE cotacoes.operacao_opcao SET estrategia_id = %s WHERE id = ANY(%s)",
                            (id_, req.operacao_ids))
    except pgerr.UniqueViolation:
        raise HTTPException(409, "já existe estratégia com este nome, ativo-objeto e data de entrada: mude o nome")
    except pgerr.UndefinedColumn:
        raise HTTPException(503, "banco sem a coluna estrategia_opcao.tipo: aplicar sql/013_estrategia_tipo.sql")
    return _detalhe(request, id_)


@router.get("/estrategias/elegiveis")
def elegiveis(request: Request):
    """Lançamentos que podem ser ligados a uma estratégia nova."""
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return {"itens": lancamentos_elegiveis(cur)}


@router.post("/estrategias/vincular/validar")
def vincular_validar(req: VincularIn, request: Request):
    return validar_vinculo(req, request)


@router.post("/estrategias/vincular", status_code=201,
             responses={409: {"description": "Nome repetido"}, 422: {"description": "Montagem incorreta"}})
def vincular_rota(req: VincularIn, request: Request):
    return vincular_estrategia(req, request)
