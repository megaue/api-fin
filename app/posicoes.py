"""Posições (ações, renda fixa, proventos) e exposição das opções, no painel.

Mesma autenticação do painel (PAINEL_TOKEN). Erro de lançamento: cancelamento (mantém histórico) ou exclusão definitiva (DELETE, com travas).
Valores de garantia/margem NÃO são calculados aqui (fase 3); o risco máximo das estratégias é indicativo.
"""
import hashlib
import json
import logging
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from psycopg import errors as pgerr
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, field_validator, model_validator

from .encerramento import EncerramentoIn, encerrar
from .nota_importacao import ImportarIn, NotaIn, importar, previa, historico as historico_notas
from .opcoes import (EstrategiaOpcaoIn, OperacaoOpcaoIn, VincularIn, criar_estrategia, criar_operacao,
                     lancamentos_elegiveis, validar_estrategia, validar_vinculo, vincular_estrategia)
from .painel import SQL_PRECOS, _q, autenticar_painel, preco_atual, subjacente

log = logging.getLogger("margem")
router = APIRouter(prefix="/painel/api", tags=["painel-posicoes"], dependencies=[Depends(autenticar_painel)])

_COD = r"^[A-Za-z0-9]+$"
_ZERO = Decimal(0)


def _up(v):
    return v.upper() if isinstance(v, str) else v


# ---------- cálculo (funções puras) ----------
def posicao_acoes(lancs: list[dict]) -> dict[str, dict]:
    """Preço médio ponderado por ativo. Compra/saldo inicial somam (taxas entram no custo); venda não altera o PM
    e realiza (preço − PM) × qtd − taxas. Lançamentos cancelados são ignorados. Venda acima da posição → ValueError.
    Day trade (compra e venda no mesmo dia) não entra na posição nem no PM: o resultado sai na apuração de IR."""
    pos: dict[str, dict] = {}
    validos = (x for x in lancs if not x.get("cancelado_em") and x.get("regime", "Comum") != "Day trade")
    for l in sorted(validos, key=lambda x: (x["data"], x["id"])):
        p = pos.setdefault(l["ativo"], {"quantidade": _ZERO, "preco_medio": _ZERO, "custo": _ZERO,
                                        "realizado": _ZERO})
        q, pr, tx = Decimal(l["quantidade"]), Decimal(l["preco"]), Decimal(l.get("taxas") or 0)
        if l["tipo"] == "venda":
            if q > p["quantidade"]:
                raise ValueError(f"venda de {q} {l['ativo']} excede a posição ({p['quantidade']}) em {l['data']}")
            p["realizado"] += (pr - p["preco_medio"]) * q - tx
            p["quantidade"] -= q
        else:
            novo = p["quantidade"] + q
            p["preco_medio"] = (p["quantidade"] * p["preco_medio"] + q * pr + tx) / novo
            p["quantidade"] = novo
        p["custo"] = p["quantidade"] * p["preco_medio"]
    return pos


def resumo_rf(titulos: list[dict], lancs: list[dict]) -> list[dict]:
    """Por título: aportado, ganhos, resgates, saldo (= aportes + ganhos − resgates) e rentabilidade (ganho/aportes)."""
    out = []
    for t in titulos:
        ls = [l for l in lancs if l["titulo_id"] == t["id"] and not l.get("cancelado_em")]
        s = lambda tp, c="valor_bruto": sum((Decimal(l[c]) for l in ls if l["tipo"] == tp), _ZERO)
        ap, ga, re_ = s("aporte"), s("ganho"), s("resgate")
        imp = sum((Decimal(l["ir_iof"]) for l in ls), _ZERO)
        out.append({**t, "aportado": ap, "ganhos_brutos": ga, "resgates": re_, "ir_iof": imp,
                    "ganhos_liquidos": ga - imp, "saldo": ap + ga - re_,
                    "rentabilidade_bruta_pct": _q(ga / ap * 100) if ap else None,
                    "rentabilidade_liquida_pct": _q((ga - imp) / ap * 100) if ap else None})
    return out


def rf_por_mes(lancs: list[dict]) -> list[dict]:
    """Receita líquida da renda fixa (ganhos − IR/IOF) por mês do lançamento, em ordem."""
    meses: dict[str, Decimal] = {}
    for l in lancs:
        if l.get("cancelado_em"):
            continue
        v = (Decimal(l["valor_bruto"]) if l["tipo"] == "ganho" else _ZERO) - Decimal(l["ir_iof"])
        if v:
            m = l["data"].strftime("%Y-%m")
            meses[m] = meses.get(m, _ZERO) + v
    return [{"mes": m, "liquido": v} for m, v in sorted(meses.items())]


RF_DIAS_MINIMOS = 15  # menos que isso entre o primeiro aporte e o último ganho não dá um ritmo confiável


def projecao_rf(titulos: list[dict], lancs: list[dict], hoje: date) -> dict:
    """Ritmo de ganho da renda fixa, medido nos próprios lançamentos de cada título ativo com saldo.

    Taxa diária = ganhos líquidos ÷ soma dos saldos de cada dia, do primeiro lançamento ao último ganho. Sobre o saldo atual
    ela dá `por_dia`; `ate_fim_mes` é o que falta lançar do último ganho até o fim do mês corrente.
    Título sem ganho lançado ou com histórico curto vai para `sem_projecao`."""
    fim_mes = date(hoje.year + hoje.month // 12, hoje.month % 12 + 1, 1) - timedelta(days=1)
    por_dia, ate_fim, fora = _ZERO, _ZERO, []
    for t in titulos:
        ls = sorted((l for l in lancs if l["titulo_id"] == t["id"] and not l.get("cancelado_em")), key=lambda l: l["data"])
        delta = lambda l: Decimal(l["valor_bruto"]) * (-1 if l["tipo"] == "resgate" else 1)
        saldo = sum((delta(l) for l in ls), _ZERO)
        if not t.get("ativo", True) or saldo <= 0 or (t.get("vencimento") and t["vencimento"] < hoje):
            continue
        ganhos = [l["data"] for l in ls if l["tipo"] == "ganho"]
        fim = max(ganhos) if ganhos else None
        if fim is None or (fim - ls[0]["data"]).days < RF_DIAS_MINIMOS:
            fora.append(t["nome"])
            continue
        ate = [l for l in ls if l["data"] <= fim]
        liquido = sum((Decimal(l["valor_bruto"]) for l in ate if l["tipo"] == "ganho"), _ZERO) - sum(
            (Decimal(l["ir_iof"]) for l in ate), _ZERO)
        saldo_dias = sum((delta(l) * (fim - l["data"]).days for l in ate), _ZERO)
        if liquido <= 0 or saldo_dias <= 0:
            fora.append(t["nome"])
            continue
        dia = saldo * liquido / saldo_dias
        por_dia += dia
        ate_fim += dia * max(0, (fim_mes - fim).days)
    return {"por_dia": por_dia.quantize(Decimal("0.0001")), "ate_fim_mes": _q(ate_fim), "sem_projecao": fora}


def exposicao_ativos(carteira: dict[str, Decimal], calls_vendidas: list[dict], calls_compradas: list[dict],
                     puts_vendidas: list[dict]) -> dict:
    """Por ativo-objeto vinculado. calls_*: {ativo, qtd, strike, vencimento}; puts: {ativo, qtd, strike, premio}.

    comprometidas = min(calls vendidas, ações); livres = ações − comprometidas.
    O excedente de calls vendidas é coberto (protegido) por call comprada com strike <= ao da vendida e
    vencimento >= ao dela; o que sobrar é DESCOBERTO.
    """
    ativos = set(carteira) | {c["ativo"] for c in calls_vendidas} | {p["ativo"] for p in puts_vendidas}
    res = {}
    for a in sorted(ativos):
        cart = Decimal(carteira.get(a, 0))
        shorts = sorted((dict(c, resta=Decimal(c["qtd"])) for c in calls_vendidas if c["ativo"] == a),
                        key=lambda c: (c["vencimento"] or date.max, c["strike"] or _ZERO))
        total = sum((c["resta"] for c in shorts), _ZERO)
        comprom = min(total, cart)
        excedente = total - comprom
        longs = [dict(c, resta=Decimal(c["qtd"])) for c in calls_compradas if c["ativo"] == a]
        protegidas, falta = _ZERO, excedente
        for s in reversed(shorts):  # o excedente recai sobre as últimas vendidas
            if falta <= 0:
                break
            parte = min(s["resta"], falta)
            for lg in longs:
                if parte <= 0:
                    break
                if (lg["strike"] is not None and s["strike"] is not None and lg["strike"] <= s["strike"]
                        and (lg["vencimento"] or date.min) >= (s["vencimento"] or date.min) and lg["resta"] > 0):
                    u = min(parte, lg["resta"])
                    lg["resta"] -= u
                    parte -= u
                    protegidas += u
            falta -= min(s["resta"], falta)
        puts = [p for p in puts_vendidas if p["ativo"] == a]
        notional = sum((Decimal(p["strike"]) * Decimal(p["qtd"]) for p in puts if p["strike"] is not None), _ZERO)
        qp = sum((Decimal(p["qtd"]) for p in puts if p["strike"] is not None), _ZERO)
        efet = sum(((Decimal(p["strike"]) - Decimal(p["premio"] or 0)) * Decimal(p["qtd"])
                    for p in puts if p["strike"] is not None), _ZERO)
        res[a] = {"ativo": a, "em_carteira": cart, "calls_vendidas": total, "comprometidas": comprom,
                  "livres": cart - comprom, "protegidas_por_call_comprada": protegidas,
                  "descobertas": excedente - protegidas, "puts_vendidas_qtd": qp,
                  "notional_puts": _q(notional), "preco_medio_efetivo_puts": _q(efet / qp) if qp else None}
    return res


# ---------- escrita ----------
def _hash(d: dict) -> str:
    return hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()


def _inserir(request: Request, tabela: str, cols: list[str], d: dict, chave: str | None, antes=None) -> dict:
    """INSERT idempotente: mesma chave+conteúdo devolve o lançamento existente; conteúdo diferente → 409."""
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return _inserir_cur(cur, tabela, cols, d, chave, antes)


def _inserir_cur(cur, tabela: str, cols: list[str], d: dict, chave: str | None, antes=None) -> dict:
    """Mesma regra de `_inserir`, na transação de quem chama."""
    h = _hash(d)
    if chave:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{tabela}:{chave}",))
        cur.execute(f"SELECT * FROM cotacoes.{tabela} WHERE idempotency_key = %s", (chave,))
        previo = cur.fetchone()
        if previo:
            if previo["hash_conteudo"] != h:
                raise HTTPException(409, "Idempotency-Key já utilizada com conteúdo diferente")
            return previo
    if antes:
        antes(cur)
    todas = [*cols, "idempotency_key", "hash_conteudo"]
    try:
        cur.execute(f"INSERT INTO cotacoes.{tabela} ({', '.join(todas)}) VALUES ({', '.join(['%s'] * len(todas))}) "
                    "RETURNING *", [*(d[c] for c in cols), chave, h])
    except pgerr.UniqueViolation:
        raise HTTPException(409, "lançamento já existente")
    return cur.fetchone()


def _garantir_ativo_objeto(cur, codigo: str):
    """Lançamentos cadastram o ativo-objeto se ele ainda não existir (sem cotação; a transação desfaz se o lançamento falhar)."""
    cur.execute("INSERT INTO cotacoes.ativo (codigo) VALUES (%s) ON CONFLICT (codigo) DO NOTHING", (codigo,))
    cur.execute("SELECT 1 FROM cotacoes.ativo WHERE codigo = %s AND strike IS NULL", (codigo,))
    if cur.fetchone() is None:
        raise HTTPException(422, f"'{codigo}' já está cadastrado como série de opção, não como ativo-objeto")


Chave = Annotated[str | None, Header(max_length=200)]


class AcaoIn(BaseModel):
    data: date
    ativo: str = Field(pattern=_COD, max_length=20)
    tipo: Literal["saldo_inicial", "compra", "venda"]
    quantidade: Decimal = Field(gt=0)
    preco: Decimal = Field(ge=0)
    taxas: Decimal = Field(default=_ZERO, ge=0)
    observacao: str | None = None
    regime: Literal["Comum", "Day trade"] = "Comum"
    exercicio_opcao: bool = Field(default=False, description="Compra/venda gerada por exercício de opção. Na venda, o "
                                  "resultado já está no IR da opção; conta só para o limite de R$ 20 mil.")
    _u = field_validator("ativo", mode="before")(_up)

    @model_validator(mode="after")
    def _regime(self):
        if self.regime == "Day trade" and (self.tipo == "saldo_inicial" or self.exercicio_opcao):
            raise ValueError("day trade só vale para compra/venda comum (sem saldo inicial nem exercício)")
        if self.exercicio_opcao and self.tipo == "saldo_inicial":
            raise ValueError("saldo inicial não vem de exercício")
        return self


_ACAO_COLS = ["data", "ativo", "tipo", "quantidade", "preco", "taxas", "observacao"]


@router.post("/lancamentos/acoes", status_code=201)
def lancar_acao(req: AcaoIn, request: Request, idempotency_key: Chave = None):
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return inserir_acao(cur, req, idempotency_key)


def inserir_acao(cur, req: AcaoIn, chave: str | None = None) -> dict:
    """Grava o lançamento de ação na transação de quem chama, conferindo a posição."""
    # campos de IR só entram (no INSERT e no hash de idempotência) quando diferentes do padrão,
    # para que reenvios antigos com a mesma Idempotency-Key continuem batendo
    d = req.model_dump()
    cols = [*_ACAO_COLS, *(c for c in ("regime", "exercicio_opcao") if d[c] != AcaoIn.model_fields[c].default)]
    d = {c: d[c] for c in cols}

    def antes(cur):
        _garantir_ativo_objeto(cur, req.ativo)
        cur.execute("SELECT id, data, ativo, tipo, quantidade, preco, taxas, regime, cancelado_em "
                    "FROM cotacoes.acao_lancamento WHERE ativo = %s", (req.ativo,))
        try:  # a posição precisa continuar válida com o novo lançamento (inclusive retroativo)
            posicao_acoes([*cur.fetchall(), {**d, "regime": req.regime, "id": 10**18, "cancelado_em": None}])
        except ValueError as e:
            raise HTTPException(422, str(e))
    return _inserir_cur(cur, "acao_lancamento", cols, d, chave, antes)


class ProventoIn(BaseModel):
    data: date
    ativo: str = Field(pattern=_COD, max_length=20)
    tipo: Literal["dividendo", "jcp", "aluguel"]
    valor_bruto: Decimal = Field(gt=0)
    ir: Decimal = Field(default=_ZERO, ge=0)
    observacao: str | None = None
    _u = field_validator("ativo", mode="before")(_up)


@router.post("/lancamentos/proventos", status_code=201)
def lancar_provento(req: ProventoIn, request: Request, idempotency_key: Chave = None):
    return _inserir(request, "provento", ["data", "ativo", "tipo", "valor_bruto", "ir", "observacao"],
                    req.model_dump(), idempotency_key,
                    lambda cur: _garantir_ativo_objeto(cur, req.ativo))


class TituloIn(BaseModel):
    nome: str = Field(min_length=1, max_length=120)
    emissor: str | None = None
    tipo: str | None = None
    indexador: str | None = None
    taxa: str | None = None
    vencimento: date | None = None
    liquidez: str | None = None


@router.post("/rf/titulos", status_code=201)
def criar_titulo(req: TituloIn, request: Request):
    d = req.model_dump()
    cols = list(d)
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        try:
            cur.execute(f"INSERT INTO cotacoes.rf_titulo ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                        "RETURNING *", [d[c] for c in cols])
        except pgerr.UniqueViolation:
            raise HTTPException(409, "título já cadastrado com este nome")
        return cur.fetchone()


class RfIn(BaseModel):
    titulo_id: int
    data: date
    tipo: Literal["aporte", "ganho", "resgate"]
    valor_bruto: Decimal = Field(gt=0)
    ir_iof: Decimal = Field(default=_ZERO, ge=0)
    observacao: str | None = None


@router.post("/lancamentos/rf", status_code=201)
def lancar_rf(req: RfIn, request: Request, idempotency_key: Chave = None):
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return inserir_rf(cur, req, idempotency_key)


def inserir_rf(cur, req: RfIn, chave: str | None = None) -> dict:
    def antes(cur):
        cur.execute("SELECT 1 FROM cotacoes.rf_titulo WHERE id = %s AND ativo", (req.titulo_id,))
        if cur.fetchone() is None:
            raise HTTPException(422, "título inexistente ou inativo")
    return _inserir_cur(cur, "rf_lancamento", ["titulo_id", "data", "tipo", "valor_bruto", "ir_iof", "observacao"],
                        req.model_dump(), chave, antes)


# ---------- opções (operações simples: entrada e saída) ----------
@router.post("/lancamentos/opcoes", status_code=201)
def lancar_opcao(req: OperacaoOpcaoIn, request: Request):
    """Entrada (abertura) de operação de opção; mesma regra de /v1/opcoes/operacoes (repetição = 409)."""
    return criar_operacao(req, request)


@router.post("/lancamentos/estrategias", status_code=201)
def lancar_estrategia(req: EstrategiaOpcaoIn, request: Request):
    """Operação composta: cabeçalho + todas as pernas de uma vez (sem pernas pendentes)."""
    return criar_estrategia(req, request)


@router.post("/lancamentos/estrategias/validar")
def conferir_estrategia(req: EstrategiaOpcaoIn, request: Request):
    """Montagem manual: confere as pernas sem gravar (erros, avisos e resumo)."""
    return validar_estrategia(req, request)


@router.get("/lancamentos/estrategias/elegiveis")
def estrategia_elegiveis(request: Request):
    """Lançamentos de opção abertos que podem ser ligados a uma estratégia nova."""
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return {"itens": lancamentos_elegiveis(cur)}


@router.post("/lancamentos/estrategias/vincular/validar")
def estrategia_vincular_validar(req: VincularIn, request: Request):
    """Confere a estratégia montada com lançamentos existentes, sem gravar."""
    return validar_vinculo(req, request)


@router.post("/lancamentos/estrategias/vincular", status_code=201)
def estrategia_vincular(req: VincularIn, request: Request):
    """Cria a estratégia e liga os lançamentos escolhidos a ela (só se a conferência passar)."""
    return vincular_estrategia(req, request)


@router.post("/lancamentos/opcoes/{operacao_id}/encerramento")
def encerrar_opcao(operacao_id: int, req: EncerramentoIn, request: Request,
                   idempotency_key: Annotated[str, Header(min_length=1, max_length=200)]):
    """Saída (recompra/venda, vencimento ou exercício), total ou parcial; mesma regra de /v1/opcoes."""
    with request.app.state.write_pool.connection() as conn:
        with conn.transaction():
            return encerrar(conn, operacao_id, req, idempotency_key)


@router.get("/lancamentos/opcoes")
def listar_opcoes(request: Request, limit: Annotated[int, Query(ge=1, le=500)] = 200):
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.vw_operacao_opcao ORDER BY (desfecho IS NULL) DESC, "
                    "data_abertura DESC, id DESC LIMIT %s", (limit,))
        return {"itens": cur.fetchall()}


# ---------- nota de negociação em PDF ----------
@router.get("/lancamentos/notas")
def listar_notas(request: Request, mes: Annotated[str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")] = None,
                 limit: Annotated[int, Query(ge=1, le=2000)] = 1000):
    """Histórico das notas importadas, com o que cada uma gravou."""
    with request.app.state.pool.connection() as conn:
        return historico_notas(conn, limit, mes)


@router.post("/lancamentos/notas/previa")
def previa_nota(req: NotaIn, request: Request):
    """Lê o PDF e cruza cada operação com o que já está lançado. Não grava nada."""
    with request.app.state.pool.connection() as conn:
        return previa(conn, req)


@router.post("/lancamentos/notas", status_code=201)
def importar_nota(req: ImportarIn, request: Request):
    """Grava as operações confirmadas na grade; tudo ou nada. Nota já importada = 409."""
    with request.app.state.write_pool.connection() as conn:
        with conn.transaction():
            return importar(conn, req)


_RE_OPCAO = re.compile(r"^[A-Z]{4}[A-X]\d{1,4}[A-Z0-9]*$")
_RE_ACAO = re.compile(r"^[A-Z]{4}\d{1,2}$")


def problema_equivalencia(app: str, b3: str | None) -> str | None:
    """Detecta o erro comum de ligar uma série de opção ao código da ação (ex.: BBDCA143 -> BBDC4)."""
    b3 = (b3 or app).upper()
    if _RE_OPCAO.match(app.upper()) and _RE_ACAO.match(b3):
        return (f"{app} é uma opção: o código B3 deve ser o da própria opção (normalmente igual à série, "
                f"ex.: {app}), não o da ação {b3}")
    return None


def _data_ref(cur) -> date:
    """Data em que o cálculo da margem confere a validade das equivalências: a data da posição (hoje).

    O MT pode estar desatualizado; a equivalência não precisa valer na data-base dele.
    """
    return date.today()


def _ativa(e: dict, d: date) -> bool:
    return e["valido_de"] <= d and (e["valido_ate"] is None or e["valido_ate"] >= d)


@router.get("/margem/importacoes/mt")
def mt_atual(request: Request):
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT data_base, criado_em FROM cotacoes.margem_importacao "
                    "WHERE fonte='MT' ORDER BY data_base DESC, criado_em DESC, id DESC LIMIT 1")
        return cur.fetchone() or {"data_base": None, "criado_em": None}


@router.post("/margem/importacoes/mt")
async def importar_mt_painel(request: Request):
    """Upload do MT{AAMMDD}.zip pelo painel: preserva as bases anteriores."""
    from .margem_rotas import MAX_UPLOAD, importar_mt_bytes
    bruto = await request.body()
    if not bruto:
        raise HTTPException(422, "arquivo vazio")
    if len(bruto) > MAX_UPLOAD:
        raise HTTPException(413, "arquivo grande demais")
    from starlette.concurrency import run_in_threadpool
    # leitura do zip + gravação no banco rodam fora do event loop (não travam as outras telas)
    return await run_in_threadpool(importar_mt_bytes, request.app.state.write_pool, bruto, False)


@router.get("/margem/equivalencias/pendentes")
def equivalencias_pendentes(request: Request):
    """Séries de opções abertas e ativos em garantia que deixam a margem estimada incompleta ou errada.

    A validade é conferida na mesma data usada pelo cálculo (hoje). ``motivo`` explica o problema.
    Sem equivalência ativa o cálculo usa o próprio código: se ele existe no MT em uso, não é pendência.
    ``sugestao_id_mt`` vem quando o mesmo código existe no MT em uso (maior data-base até hoje).
    """
    from . import margem_dados as dados
    from .margem_rotas import CONTA
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        ref = _data_ref(cur)
        equiv = dados.carregar_equivalencias(cur)
        opcoes, _ = dados.carregar_opcoes(cur)
        garantias = dados.carregar_garantias(cur, CONTA, date.today())
        itens, sem_ativa = [], set()
        for c in sorted({*opcoes, *garantias}):
            at = [e for e in equiv if e["app"] == c and _ativa(e, ref)]
            if not at:
                sem_ativa.add(c)
                fut = [e for e in equiv if e["app"] == c and e["valido_de"] > ref]
                motivo = (f"equivalência só vale a partir de {min(e['valido_de'] for e in fut)}, depois de hoje ({ref})"
                          if fut else "sem equivalência")
            elif len({e["b3"] for e in at}) > 1:
                motivo = "equivalência ambígua: " + ", ".join(sorted({e["b3"] for e in at}))
            else:
                motivo = problema_equivalencia(c, at[0]["b3"])
            if motivo:
                itens.append({"app": c, "tipo": "opcao" if c in opcoes else "garantia", "motivo": motivo})
        datas = [d for d in dados.datas_mt(cur) if d <= ref] if itens else []
        ids = dados.ids_mt(cur, max(datas), [it["app"] for it in itens]) if datas else {}
    itens = [it for it in itens if not (it["app"] in sem_ativa and it["app"] in ids)]
    for it in itens:
        it["sugestao_id_mt"] = ids.get(it["app"])
    return {"data_referencia": ref.isoformat(), "itens": itens}


class EquivalenciaIn(BaseModel):
    app: str = Field(min_length=1, max_length=40)
    b3: str | None = Field(default=None, max_length=40)
    id_mt: str = Field(min_length=1, max_length=40)
    valido_de: date | None = None

    @field_validator("app", "b3", "id_mt")
    @classmethod
    def _limpa(cls, v):
        return (v.strip().upper() or None) if v is not None else v


class EquivalenciaAlt(BaseModel):
    b3: str | None = Field(default=None, max_length=40)
    id_mt: str | None = Field(default=None, max_length=40)
    valido_de: date | None = None
    valido_ate: date | None = None

    @field_validator("b3", "id_mt")
    @classmethod
    def _limpa(cls, v):
        return (v.strip().upper() or None) if v is not None else v


@router.get("/margem/equivalencias")
def listar_equivalencias(request: Request, app: str | None = None):
    q = "SELECT id, app, b3, isin, id_mt, valido_de, valido_ate, fonte FROM cotacoes.margem_equivalencia"
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        ref = _data_ref(cur)
        cur.execute(q + (" WHERE app = %s" if app else "") + " ORDER BY app, valido_de DESC",
                    (app.strip().upper(),) if app else ())
        itens = cur.fetchall()
    for e in itens:
        e["ativa_no_calculo"] = _ativa(e, ref)
        e["alerta"] = problema_equivalencia(e["app"], e["b3"])
    return {"data_referencia": ref.isoformat(), "itens": itens}


@router.post("/margem/equivalencias")
def informar_equivalencia(req: EquivalenciaIn, request: Request):
    """Cadastro manual app → B3/MT (b3 vazio = mesmo código do app).

    Validade padrão = hoje (vale já no cálculo). Equivalências abertas anteriores do
    mesmo código são encerradas na véspera, para não ficarem duas ativas (ambiguidade).
    """
    from . import margem_dados as dados
    erro = problema_equivalencia(req.app, req.b3)
    if erro:
        raise HTTPException(422, erro)
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        linha = {"app": req.app, "b3": req.b3 or req.app, "isin": None, "id_mt": req.id_mt,
                 "valido_de": req.valido_de or _data_ref(cur)}
        n = dados.gravar_equivalencias(cur, [linha], "painel")
        if n == 0:
            raise HTTPException(409, "já existe equivalência com essa data de início para esse código: edite-a")
        cur.execute("UPDATE cotacoes.margem_equivalencia SET valido_ate = %s::date - 1 "
                    "WHERE app = %s AND valido_de < %s AND (valido_ate IS NULL OR valido_ate >= %s)",
                    (linha["valido_de"], req.app, linha["valido_de"], linha["valido_de"]))
        encerradas = cur.rowcount
    return {"gravadas": n, "encerradas": encerradas, **{k: str(v) for k, v in linha.items() if v is not None}}


@router.put("/margem/equivalencias/{id_}")
def alterar_equivalencia(id_: int, req: EquivalenciaAlt, request: Request):
    """Corrige uma equivalência (ex.: código B3 errado). Campos ausentes ficam como estão."""
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.margem_equivalencia WHERE id = %s FOR UPDATE", (id_,))
        atual = cur.fetchone()
        if atual is None:
            raise HTTPException(404, "equivalência não encontrada")
        novo = {k: v for k, v in req.model_dump(exclude_unset=True).items()}
        if "b3" in novo and novo["b3"] is None:
            novo["b3"] = atual["app"]
        if "id_mt" in novo and novo["id_mt"] is None:
            raise HTTPException(422, "id_mt não pode ficar vazio")
        if "valido_de" in novo and novo["valido_de"] is None:
            raise HTTPException(422, "valido_de não pode ficar vazio")
        fim = {**atual, **novo}
        erro = problema_equivalencia(atual["app"], fim["b3"])
        if erro:
            raise HTTPException(422, erro)
        if fim["valido_ate"] is not None and fim["valido_ate"] < fim["valido_de"]:
            raise HTTPException(422, "valido_ate anterior a valido_de")
        if not novo:
            return atual
        sets = ", ".join(f"{k} = %s" for k in novo)
        try:
            cur.execute(f"UPDATE cotacoes.margem_equivalencia SET {sets}, fonte = 'painel' WHERE id = %s RETURNING *",
                        [*novo.values(), id_])
        except pgerr.UniqueViolation:
            raise HTTPException(409, "já existe equivalência com essa data de início para esse código")
        return cur.fetchone()


@router.delete("/margem/equivalencias/{id_}")
def excluir_equivalencia(id_: int, request: Request):
    with request.app.state.write_pool.connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM cotacoes.margem_equivalencia WHERE id = %s", (id_,))
        if cur.rowcount == 0:
            raise HTTPException(404, "equivalência não encontrada")
    return {"excluida": True, "id": id_}


class CancelarIn(BaseModel):
    motivo: str = Field(min_length=3, max_length=500)


_TABELAS = {"acoes": "acao_lancamento", "proventos": "provento", "rf": "rf_lancamento",
            "futuros": "futuro_operacao"}


@router.post("/lancamentos/{tipo}/{id_}/cancelar")
def cancelar(tipo: Literal["acoes", "proventos", "rf", "futuros"], id_: int, req: CancelarIn, request: Request):
    t = _TABELAS[tipo]
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT * FROM cotacoes.{t} WHERE id = %s FOR UPDATE", (id_,))
        atual = cur.fetchone()
        if atual is None:
            raise HTTPException(404, "lançamento não encontrado")
        if atual["cancelado_em"] is not None:
            raise HTTPException(409, "lançamento já cancelado")
        if tipo == "acoes":  # cancelar uma compra não pode deixar uma venda posterior sem saldo
            cur.execute("SELECT id, data, ativo, tipo, quantidade, preco, taxas, regime, cancelado_em "
                        "FROM cotacoes.acao_lancamento WHERE ativo = %s AND id <> %s", (atual["ativo"], id_))
            try:
                posicao_acoes(cur.fetchall())
            except ValueError as e:
                raise HTTPException(422, "cancelamento deixaria a posição negativa: " + str(e))
        cur.execute(f"UPDATE cotacoes.{t} SET cancelado_em = now(), motivo_cancelamento = %s WHERE id = %s RETURNING *",
                    (req.motivo, id_))
        return cur.fetchone()



def bloqueio_exclusao_opcao(op: dict, tem_partes: bool, tem_encerramento: bool, em_perna: bool = False) -> str | None:
    """Uma operação de opção só pode ser apagada se for um lote original, em aberto e sem vínculos."""
    if op.get("lote_origem_id") is not None:
        return "lote resultante de encerramento parcial: apague a operação original"
    if op.get("desfecho") is not None or tem_partes or tem_encerramento:
        return "operação já tem saída registrada (encerramento total ou parcial)"
    if op.get("estrategia_id") is not None or em_perna:
        return "operação faz parte de uma estratégia"
    return None


@router.delete("/lancamentos/{tipo}/{id_}")
def excluir(tipo: Literal["acoes", "proventos", "rf", "futuros", "opcoes"], id_: int, request: Request):
    """Exclusão definitiva (pedido do usuário). Bloqueada quando deixaria dados inconsistentes."""
    t = "operacao_opcao" if tipo == "opcoes" else _TABELAS[tipo]
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT * FROM cotacoes.{t} WHERE id = %s FOR UPDATE", (id_,))
        atual = cur.fetchone()
        if atual is None:
            raise HTTPException(404, "lançamento não encontrado")
        if tipo == "acoes" and atual["cancelado_em"] is None:
            cur.execute("SELECT id, data, ativo, tipo, quantidade, preco, taxas, regime, cancelado_em "
                        "FROM cotacoes.acao_lancamento WHERE ativo = %s AND id <> %s", (atual["ativo"], id_))
            try:
                posicao_acoes(cur.fetchall())
            except ValueError as e:
                raise HTTPException(422, "exclusão deixaria a posição negativa: " + str(e))
        if tipo == "opcoes":
            cur.execute("SELECT EXISTS (SELECT 1 FROM cotacoes.operacao_opcao WHERE lote_origem_id = %s) AS partes, "
                        "EXISTS (SELECT 1 FROM cotacoes.operacao_opcao_encerramento "
                        "        WHERE operacao_origem_id = %s OR operacao_encerrada_id = %s) AS enc",
                        (id_, id_, id_))  # pernas de estratégia: estrategia_id na própria linha (sql/010)
            v = cur.fetchone()
            motivo = bloqueio_exclusao_opcao(atual, v["partes"], v["enc"])
            if motivo:
                raise HTTPException(409, "não é possível excluir: " + motivo)
        try:
            cur.execute(f"DELETE FROM cotacoes.{t} WHERE id = %s", (id_,))
        except pgerr.InsufficientPrivilege:
            raise HTTPException(403, f"o usuário do banco não tem permissão de DELETE em cotacoes.{t}")
        except pgerr.ForeignKeyViolation as e:
            raise HTTPException(409, "não é possível excluir: outro registro depende deste lançamento"
                                     + (f" ({e.diag.table_name})" if e.diag.table_name else ""))
        return {"excluido": True, "tipo": tipo, "id": id_}


# ---------- leitura ----------
@router.get("/lancamentos/{tipo}")
def listar(tipo: Literal["acoes", "proventos", "rf", "futuros"], request: Request, cancelados: bool = False,
           limit: Annotated[int, Query(ge=1, le=1000)] = 200):
    t = _TABELAS[tipo]
    cond = "" if cancelados else "WHERE cancelado_em IS NULL"
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT * FROM cotacoes.{t} {cond} ORDER BY data DESC, id DESC LIMIT %s", (limit,))
        return {"itens": cur.fetchall()}


@router.get("/rf/titulos")
def listar_titulos(request: Request):
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.rf_titulo ORDER BY ativo DESC, nome")
        return {"itens": cur.fetchall()}


def _precos(cur, codigos: set[str]) -> dict:
    if not codigos:
        return {}
    cur.execute(SQL_PRECOS, (list(codigos),))
    return {r["codigo"]: r for r in cur.fetchall()}


SQL_RESULT_OPCOES = """
SELECT v.serie, o.ativo_objeto, v.resultado_tributavel AS resultado
FROM cotacoes.vw_operacao_opcao v
JOIN cotacoes.operacao_opcao o ON o.id = v.id
WHERE v.desfecho IS NOT NULL AND v.desfecho <> 'Exercício' AND v.resultado_tributavel IS NOT NULL
"""


def resultado_opcoes_por_ativo(linhas: list[dict], candidatos: set[str], preferidos: set[str],
                               raizes: dict[str, str]) -> dict[str, Decimal]:
    """Soma o resultado das opções encerradas por ativo-objeto. Sem vínculo, infere pela raiz de 4 letras da série
    (tabela raiz_ativo; depois ativos em carteira; depois qualquer ativo conhecido)."""
    out: dict[str, Decimal] = {}
    for r in linhas:
        a = r["ativo_objeto"]
        if not a:
            raiz = r["serie"][:4]
            cands = sorted(c for c in candidatos if c[:4] == raiz)
            a = raizes.get(raiz) or next((c for c in cands if c in preferidos), None) or (cands[0] if cands else None)
        if a:
            out[a] = out.get(a, _ZERO) + Decimal(r["resultado"])
    return out


def preco_medio_ajustado(custo: Decimal, quantidade: Decimal, resultado_opcoes: Decimal) -> Decimal | None:
    """PM descontando o resultado líquido (ganho − perda) das opções já encerradas e os proventos líquidos do ativo."""
    if quantidade <= 0:
        return None
    return (custo - resultado_opcoes) / quantidade


def resultado_ajustado(nao_realizado: Decimal | None, resultado_opcoes: Decimal, proventos: Decimal,
                       custo: Decimal) -> tuple[Decimal | None, Decimal | None]:
    """Resultado não realizado + resultado das opções + proventos líquidos, em R$ e % sobre o custo."""
    if nao_realizado is None:
        return None, None
    v = nao_realizado + resultado_opcoes + proventos
    return v, (v / custo * 100 if custo else None)


@router.get("/posicoes")
def posicoes(request: Request):
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.acao_lancamento")
        lancs = cur.fetchall()
        cur.execute("SELECT * FROM cotacoes.provento WHERE cancelado_em IS NULL")
        provs = cur.fetchall()
        cur.execute("SELECT * FROM cotacoes.rf_titulo ORDER BY nome")
        titulos = cur.fetchall()
        cur.execute("SELECT * FROM cotacoes.rf_lancamento")
        rfl = cur.fetchall()
        pos = posicao_acoes(lancs)
        precos = _precos(cur, set(pos))
        exp = _exposicao(cur)
        cur.execute(SQL_RESULT_OPCOES)
        linhas_op = cur.fetchall()
        cur.execute("SELECT codigo FROM cotacoes.ativo WHERE strike IS NULL")
        conhecidos = {r["codigo"] for r in cur.fetchall()}
        cur.execute("SELECT raiz, ativo_objeto FROM cotacoes.raiz_ativo")
        raizes = {r["raiz"]: r["ativo_objeto"] for r in cur.fetchall()}
    res_op = resultado_opcoes_por_ativo(linhas_op, conhecidos | set(pos), set(pos), raizes)
    acoes, tot_custo, tot_valor, tot_real = [], _ZERO, _ZERO, _ZERO
    prov_por = {}
    for p in provs:
        prov_por[p["ativo"]] = prov_por.get(p["ativo"], _ZERO) + Decimal(p["valor_bruto"]) - Decimal(p["ir"])
    for a, p in sorted(pos.items()):
        px = preco_atual(precos.get(a))
        valor = _q(p["quantidade"] * px) if px is not None else None
        nao_real = _q(valor - p["custo"]) if valor is not None else None
        e = exp["ativos"].get(a, {})
        ro = res_op.get(a, _ZERO)
        pma = preco_medio_ajustado(p["custo"], p["quantidade"], ro + prov_por.get(a, _ZERO))
        raj, raj_pct = resultado_ajustado(nao_real, ro, prov_por.get(a, _ZERO), p["custo"])
        acoes.append({"ativo": a, "quantidade": p["quantidade"], "preco_medio": _q(p["preco_medio"]),
                      "custo": _q(p["custo"]), "resultado_opcoes": _q(ro),
                      "preco_medio_ajustado": _q(pma) if pma is not None else None, "preco_atual": px, "valor_atual": valor,
                      "resultado_nao_realizado": nao_real,
                      "resultado_pct": _q(nao_real / p["custo"] * 100) if nao_real is not None and p["custo"] else None,
                      "resultado_ajustado": _q(raj) if raj is not None else None,
                      "resultado_ajustado_pct": _q(raj_pct) if raj_pct is not None else None,
                      "resultado_realizado": _q(p["realizado"]), "proventos_liquidos": _q(prov_por.get(a, _ZERO)),
                      "comprometidas": e.get("comprometidas", _ZERO), "livres": e.get("livres", p["quantidade"]),
                      "descobertas": e.get("descobertas", _ZERO)})
        tot_custo += p["custo"]
        tot_valor += valor if valor is not None else p["custo"]
        tot_real += p["realizado"]
    acoes.sort(key=lambda x: x["valor_atual"] if x["valor_atual"] is not None else x["custo"], reverse=True)
    rf = resumo_rf(titulos, rfl)
    return {"acoes": acoes, "total_acoes": {"custo": _q(tot_custo), "valor_atual": _q(tot_valor),
                                            "realizado": _q(tot_real),
                                            "proventos_liquidos": _q(sum(prov_por.values(), _ZERO))},
            "renda_fixa": rf, "total_rf": {"aportado": sum((r["aportado"] for r in rf), _ZERO),
                                           "saldo": sum((r["saldo"] for r in rf), _ZERO),
                                           "ganhos_brutos": sum((r["ganhos_brutos"] for r in rf), _ZERO)},
            "rf_mensal": rf_por_mes(rfl), "rf_projecao": projecao_rf(titulos, rfl, date.today()),
            "aviso": "Preço atual = última cotação cadastrada; preço médio inclui taxas de compra. PM ajustado = (custo − resultado das opções encerradas sem exercício − proventos líquidos) ÷ quantidade; Resultado ajustado = resultado + resultado das opções + proventos líquidos (% sobre o custo); operações exercidas não entram; sem vínculo, o ativo é inferido pela raiz da série."}


SQL_EXPO_OPS = """
SELECT v.id, v.serie, v.tipo, v.lado, v.quantidade, v.premio_unitario, o.ativo_objeto, o.ativo_objeto_origem, o.estrategia_id,
       a.vencimento, coalesce(v.strike, a.strike) AS strike
FROM cotacoes.vw_operacao_opcao v
JOIN cotacoes.operacao_opcao o ON o.id = v.id
LEFT JOIN cotacoes.ativo a ON a.codigo = v.serie
WHERE v.desfecho IS NULL ORDER BY v.data_abertura, v.id
"""


def _exposicao(cur) -> dict:
    cur.execute("SELECT * FROM cotacoes.acao_lancamento")
    carteira = {a: p["quantidade"] for a, p in posicao_acoes(cur.fetchall()).items() if p["quantidade"] > 0}
    cur.execute(SQL_EXPO_OPS)
    ops = cur.fetchall()
    cur.execute("SELECT * FROM cotacoes.vw_estrategia_opcao WHERE situacao = 'Em aberto' ORDER BY vencimento, id")
    ests = cur.fetchall()
    ids_est = {e["id"] for e in ests}
    cur.execute("SELECT codigo FROM cotacoes.ativo WHERE strike IS NULL")
    candidatos = [r["codigo"] for r in cur.fetchall()]
    precos = _precos(cur, set(candidatos) | {o["serie"] for o in ops})

    cv, cc, pv, sem = [], [], [], []
    for o in ops:
        if o["estrategia_id"] in ids_est:  # estratégia íntegra: entra pelo bloco de estratégias
            continue
        item = {"ativo": o["ativo_objeto"], "qtd": Decimal(o["quantidade"]), "strike": o["strike"],
                "vencimento": o["vencimento"], "premio": o["premio_unitario"]}
        if o["ativo_objeto"] is None:
            sug = subjacente(o["serie"], o["strike"], candidatos, precos)["ativo_objeto"]
            sem.append({"origem": "operacao", "id": o["id"], "serie": o["serie"], "tipo": o["tipo"], "lado": o["lado"],
                        "quantidade": o["quantidade"], "strike": o["strike"], "vencimento": o["vencimento"],
                        "sugestao_inferida": sug})
        elif o["tipo"] == "CALL":
            (cv if o["lado"] == "Venda" else cc).append(item)
        elif o["tipo"] == "PUT" and o["lado"] == "Venda":
            pv.append(item)
    estr = []
    for e in ests:
        for p in (o for o in ops if o["estrategia_id"] == e["id"]):
            q = Decimal(p["quantidade"])
            if q <= 0:
                continue
            item = {"ativo": e["ativo_objeto"], "qtd": q, "strike": p["strike"], "vencimento": p["vencimento"],
                    "premio": p["premio_unitario"]}
            if p["tipo"] == "CALL":
                (cv if p["lado"] == "Venda" else cc).append(item)
            elif p["lado"] == "Venda":
                pv.append(item)
        estr.append({"id": e["id"], "nome": e["nome"], "ativo_objeto": e["ativo_objeto"], "vencimento": e["vencimento"],
                     "pernas_executadas": e["pernas_executadas"], "pernas": e["pernas"],
                     "risco_maximo": e["risco_maximo"], "credito_total": e["credito_total"],
                     "garantia": "a confirmar com a Clear (fase 3)"})
    ativos = exposicao_ativos(carteira, cv, cc, pv)
    tot = {"notional_puts": _q(sum((a["notional_puts"] for a in ativos.values()), _ZERO)),
           "descobertas": sum((a["descobertas"] for a in ativos.values()), _ZERO),
           "risco_maximo_estrategias": _q(sum((Decimal(e["risco_maximo"] or 0) for e in estr), _ZERO))}
    return {"ativos": ativos, "estrategias": estr, "sem_vinculo": sem, "totais": tot}


def calcular_alavancagem(livres: dict[str, Decimal], precos: dict, rf_saldo: Decimal, notional: Decimal) -> dict:
    """Capital disponível (ações livres a preço atual + saldo de renda fixa) x notional das puts vendidas.

    cobertura_pct = capital / notional * 100; uso_pct = notional / capital * 100 (>100% = alavancado).
    """
    valor, sem_cotacao = _ZERO, []
    for a, q in sorted(livres.items()):
        if q <= 0:
            continue
        px = preco_atual(precos.get(a))
        if px is None:
            sem_cotacao.append(a)
        else:
            valor += Decimal(q) * px
    capital = valor + rf_saldo
    dif = capital - notional
    uso = notional / capital * 100 if capital > 0 else None
    if notional <= 0:
        status = "sem_puts"
    elif capital <= 0 or notional > capital:
        status = "alavancado"
    elif notional >= capital * Decimal("0.8"):
        status = "atencao"
    else:
        status = "ok"
    return {"acoes_livres_valor": _q(valor), "renda_fixa_saldo": _q(rf_saldo), "capital_disponivel": _q(capital),
            "notional_puts": _q(notional), "diferenca": _q(dif),
            "uso_pct": _q(uso) if uso is not None else None,
            "diferenca_pct": _q(dif / notional * 100) if notional > 0 else None,
            "status": status, "ativos_sem_cotacao": sem_cotacao}


def _margem_exposicao(request: Request) -> dict:
    """Indicadores de margem (proxy_hp2) para a tela de exposição. Só leitura: não grava resultado.

    Qualquer falha (parâmetros não importados, tabelas ausentes) vira indisponível, sem derrubar a exposição.
    """
    from datetime import date
    from fastapi import HTTPException
    from .margem_rotas import _montar
    try:
        with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            r = _montar(cur, date.today())[0]
    except HTTPException as e:
        log.warning("margem_indisponivel motivo=%s", e.detail)
        return {"disponivel": False, "motivo": str(e.detail)}
    except Exception:
        log.exception("margem_indisponivel erro inesperado")
        return {"disponivel": False, "motivo": "margem indisponível (parâmetros ou tabelas não carregados)"}
    return {"disponivel": True, "estado": r["estado"], "data_base_mt": r["data_base_mt"],
            "margem_consumida": r["R"], "margem_excedente": r["excedente"], "aporte": r["aporte"],
            "garantia_total_reconhecida": r["G"], "uso_pct": r["uso_pct"], "alertas": r["alertas"],
            "metodo": r["metodo"]}


@router.get("/exposicao")
def exposicao(request: Request):
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        d = _exposicao(cur)
        livres = {a: Decimal(v["livres"]) for a, v in d["ativos"].items()}
        precos = _precos(cur, set(livres))
        cur.execute("SELECT * FROM cotacoes.acao_lancamento")
        pms = {k: q["preco_medio"] for k, q in posicao_acoes(cur.fetchall()).items() if q["quantidade"] > 0}
        cur.execute("SELECT * FROM cotacoes.rf_titulo")
        titulos = cur.fetchall()
        cur.execute("SELECT * FROM cotacoes.rf_lancamento")
        rfl = cur.fetchall()
    rf_saldo = sum((r["saldo"] for r in resumo_rf(titulos, rfl)), _ZERO)
    alav = calcular_alavancagem(livres, precos, rf_saldo, Decimal(d["totais"]["notional_puts"]))
    ativos = []
    for v in d["ativos"].values():
        px = preco_atual(precos.get(v["ativo"]))
        ativos.append({**v, "preco_atual": px, "preco_medio": _q(pms[v["ativo"]]) if v["ativo"] in pms else None,
                       "valor_livre": _q(Decimal(v["livres"]) * px) if px is not None else None})
    return {**d, "ativos": ativos, "alavancagem": alav, "margem": _margem_exposicao(request),
            "aviso": "Estimativa gerencial; a garantia exigida pela corretora/B3 não é calculada aqui. "
                     "Operação sem ativo vinculado não conta como coberta."}


class VinculoIn(BaseModel):
    operacao_id: int
    ativo_objeto: str = Field(pattern=_COD, max_length=20)
    _u = field_validator("ativo_objeto", mode="before")(_up)


@router.post("/exposicao/vinculo")
def vincular(req: VinculoIn, request: Request):
    with request.app.state.write_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        _garantir_ativo_objeto(cur, req.ativo_objeto)
        cur.execute("UPDATE cotacoes.operacao_opcao SET ativo_objeto = %s, ativo_objeto_origem = 'confirmado' "
                    "WHERE id = %s RETURNING id, serie, ativo_objeto, ativo_objeto_origem",
                    (req.ativo_objeto, req.operacao_id))
        r = cur.fetchone()
        if r is None:
            raise HTTPException(404, "operação não encontrada")
        return r


# ---------- evolução da rentabilidade (snapshot mensal) ----------
MES_INICIAL = "2026-12"


class RentabilidadeIn(BaseModel):
    patrimonio: Decimal
    capital: Decimal
    realizado: Decimal
    nao_realizado: Decimal


@router.get("/rentabilidade")
def rentabilidade(request: Request):
    """Série mensal gravada (um ponto por mês, a partir de dez/2026). Sem a tabela (sql 008): lista vazia."""
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        try:
            cur.execute("SELECT mes, patrimonio, capital, realizado, nao_realizado, resultado_total, retorno_pct, atualizado_em "
                        "FROM cotacoes.rentabilidade_mensal WHERE mes >= %s ORDER BY mes", (MES_INICIAL,))
        except pgerr.UndefinedTable:
            return {"meses": [], "tabela_ausente": True}
        return {"meses": cur.fetchall(), "tabela_ausente": False}


@router.post("/rentabilidade")
def gravar_rentabilidade(req: RentabilidadeIn, request: Request):
    """Grava/atualiza o ponto do mês corrente (o último valor do mês fica como fechamento)."""
    mes = date.today().strftime("%Y-%m")
    if mes < MES_INICIAL:
        return {"gravado": False, "motivo": "antes do mês inicial"}
    total = req.realizado + req.nao_realizado
    ret = (total / req.capital * 100).quantize(Decimal("0.01")) if req.capital > 0 else None
    with request.app.state.write_pool.connection() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                "INSERT INTO cotacoes.rentabilidade_mensal (mes, patrimonio, capital, realizado, nao_realizado, resultado_total, retorno_pct) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (mes) DO UPDATE SET patrimonio=EXCLUDED.patrimonio, "
                "capital=EXCLUDED.capital, realizado=EXCLUDED.realizado, nao_realizado=EXCLUDED.nao_realizado, "
                "resultado_total=EXCLUDED.resultado_total, retorno_pct=EXCLUDED.retorno_pct, atualizado_em=now()",
                (mes, req.patrimonio, req.capital, req.realizado, req.nao_realizado, total, ret))
        except pgerr.UndefinedTable:
            raise HTTPException(503, "tabela rentabilidade_mensal ausente (aplicar sql/008)")
    return {"gravado": True, "mes": mes}
