"""Painel web: operações abertas (simples e estratégias), IR do mês e histórico.

Protegido por token próprio (PAINEL_TOKEN), distinto do API_TOKEN do integrador.
Os valores de IR são ESTIMATIVA gerencial; não substituem apuração contábil.
"""
import hmac
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg import errors as pgerr
from psycopg.rows import dict_row
from starlette.concurrency import run_in_threadpool

from . import b3_cotahist, darf as pagamentos_darf
from .config import settings
from .mais_retorno import TZ, MaisRetornoError, atualizar as atualizar_precos

_bearer = HTTPBearer(auto_error=False)
ABAS_PAINEL = {"", "abertas", "ir", "historico", "posicoes", "exposicao", "lancamentos", "notas",
               "importar-nota"}  # endereço antigo de "notas"
_HTML = Path(__file__).parent / "static" / "painel.html"

ALIQUOTAS = {"swing": Decimal("0.15"), "day": Decimal("0.20")}
_D2 = Decimal("0.01")


def autenticar_painel(cred: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]):
    if not settings.painel_token:
        raise HTTPException(503, "painel desativado: defina PAINEL_TOKEN")
    if cred is None or not hmac.compare_digest(cred.credentials.encode(), settings.painel_token.encode()):
        raise HTTPException(401, "token inválido ou ausente", headers={"WWW-Authenticate": "Bearer"})


# a página em si não traz dado nenhum; os dados exigem o token
pagina = APIRouter()
router = APIRouter(prefix="/painel/api", tags=["painel"], dependencies=[Depends(autenticar_painel)])


@pagina.get("/painel", response_class=HTMLResponse, include_in_schema=False)
@pagina.get(
    "/painel/{aba}",
    response_class=HTMLResponse,
    include_in_schema=False,
)
def painel_html(aba: str = ""):
    # SPA: cada aba tem URL própria (/painel/lancamentos etc.); o JS lê o caminho
    if aba not in ABAS_PAINEL:
        raise HTTPException(404, "aba inexistente")
    return HTMLResponse(_HTML.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


def _q(v) -> Decimal:
    return Decimal(v).quantize(_D2, ROUND_HALF_UP)


LIMITE_ISENCAO_ACOES = Decimal("20000")  # IN RFB 1585/2015, art. 59, I: vendas de ações à vista (comum) no mês
CATEGORIAS = ("swing", "day")


def _cat(regime: str | None) -> str:
    return "day" if regime == "Day trade" else "swing"


def resultados_acoes_ir(lancs: list[dict]) -> tuple[list[dict], list[dict]]:
    """Vendas de ações para a apuração de IR.

    Comum: (preço − PM) × qtd − taxas da venda, com o PM das compras comuns (mesma regra de posicao_acoes).
    Day trade: por ativo e dia, valor vendido − valor comprado − taxas do dia; exige compra e venda da mesma
    quantidade no dia (senão vai para pendências: separe a parte que ficou em carteira como 'Comum').
    Venda por exercício de opção: resultado zero aqui (já está na opção), mas o valor conta no limite de R$ 20 mil.
    """
    itens, pend = [], []
    pos: dict[str, list[Decimal]] = {}  # ativo -> [quantidade, preço médio]
    dt: dict[tuple, dict] = {}
    for l in sorted((x for x in lancs if not x.get("cancelado_em")), key=lambda x: (x["data"], x["id"])):
        q, pr, tx = Decimal(l["quantidade"]), Decimal(l["preco"]), Decimal(l.get("taxas") or 0)
        if l.get("regime", "Comum") == "Day trade":
            d = dt.setdefault((l["data"], l["ativo"]), {"cq": Decimal(0), "cv": Decimal(0), "vq": Decimal(0),
                                                        "vv": Decimal(0), "tx": Decimal(0), "ids": []})
            k = ("vq", "vv") if l["tipo"] == "venda" else ("cq", "cv")
            d[k[0]] += q
            d[k[1]] += q * pr
            d["tx"] += tx
            d["ids"].append(l["id"])
            continue
        p = pos.setdefault(l["ativo"], [Decimal(0), Decimal(0)])
        if l["tipo"] == "venda":
            if q > p[0]:
                pend.append({"data": l["data"], "ativo": l["ativo"], "ids": [l["id"]],
                             "motivo": f"venda de {q} excede a posição ({p[0]})"})
                continue
            exerc = bool(l.get("exercicio_opcao"))
            itens.append({"data": l["data"], "ativo": l["ativo"], "regime": "Comum", "quantidade": q,
                          "valor_venda": q * pr, "exercicio_opcao": exerc, "ids": [l["id"]],
                          "resultado": Decimal(0) if exerc else (pr - p[1]) * q - tx})
            p[0] -= q
        else:
            novo = p[0] + q
            p[1] = (p[0] * p[1] + q * pr + tx) / novo
            p[0] = novo
    for (dia, ativo), d in sorted(dt.items()):
        if d["cq"] != d["vq"]:
            pend.append({"data": dia, "ativo": ativo, "ids": d["ids"],
                         "motivo": f"day trade com compra ({d['cq']}) e venda ({d['vq']}) de quantidades diferentes"})
            continue
        itens.append({"data": dia, "ativo": ativo, "regime": "Day trade", "quantidade": d["vq"],
                      "valor_venda": d["vv"], "exercicio_opcao": False, "ids": d["ids"],
                      "preco_compra": d["cv"] / d["cq"], "preco_venda": d["vv"] / d["vq"], "resultado": d["vv"] - d["cv"] - d["tx"]})
    return itens, pend


def apurar_ir(ops: list[dict], acoes: list[dict] = (), futuros: list[dict] = ()) -> list[dict]:
    """Apuração mensal por categoria (comum/"swing" e day trade), com compensação de prejuízo.

    ops: opções, dicts com data_desfecho, regime, resultado_tributavel (já líquido de taxas).
    acoes: vendas de ações (saída de resultados_acoes_ir): data, regime, resultado, valor_venda.
    futuros: day trade de minicontratos: data, regime, resultado (já líquido de taxas).
    IN RFB 1585/2015: ações, opções e futuros somam e compensam prejuízo entre si dentro da mesma categoria (art. 64);
    day trade só com day trade (art. 65 §§ 10-11). Lucro líquido com ações comuns é isento no mês em que as vendas
    de ações não passam de R$ 20 mil (art. 59, I); prejuízo nesse mês continua compensável.
    Prejuízo é levado para os meses seguintes. Retorna uma linha por mês com o detalhe por categoria.
    """
    zero = lambda: {"opcoes": Decimal(0), "acoes": Decimal(0), "vendas_acoes": Decimal(0),
                    "futuros": Decimal(0)}
    por: dict[tuple[str, str], dict] = defaultdict(zero)
    for o in ops:
        por[(o["data_desfecho"].strftime("%Y-%m"), _cat(o["regime"]))]["opcoes"] += Decimal(o["resultado_tributavel"])
    for a in acoes:
        x = por[(a["data"].strftime("%Y-%m"), _cat(a["regime"]))]
        x["acoes"] += Decimal(a["resultado"])
        x["vendas_acoes"] += Decimal(a["valor_venda"])
    for f in futuros:
        por[(f["data"].strftime("%Y-%m"), _cat(f["regime"]))]["futuros"] += Decimal(f["resultado"])
    meses = sorted({m for m, _ in por})
    saldo = {c: Decimal(0) for c in CATEGORIAS}  # prejuízo acumulado a compensar (>= 0)
    saida = []
    for mes in meses:
        linha = {"mes": mes, "categorias": {}, "resultado_mes": Decimal(0), "resultado_opcoes_mes": Decimal(0),
                 "imposto_devido": Decimal(0)}
        for cat in CATEGORIAS:
            x = por.get((mes, cat)) or zero()
            r_op, r_ac, r_fu = (x[k].quantize(_D2) for k in ("opcoes", "acoes", "futuros"))
            isento = r_ac if (cat == "swing" and r_ac > 0 and x["vendas_acoes"] <= LIMITE_ISENCAO_ACOES) else Decimal(0)
            res = r_op + r_ac + r_fu - isento
            ant = saldo[cat]
            if res < 0:
                usado, base, novo = Decimal(0), Decimal(0), ant - res
            else:
                usado = min(ant, res)
                base, novo = res - usado, ant - usado
            imp = (base * ALIQUOTAS[cat]).quantize(_D2, ROUND_HALF_UP)
            saldo[cat] = novo
            linha["categorias"][cat] = {
                "resultado": res, "resultado_opcoes": r_op, "resultado_acoes": r_ac, "acoes_isento": isento,
                "resultado_futuros": r_fu,
                "vendas_acoes": x["vendas_acoes"].quantize(_D2),
                "prejuizo_anterior": ant.quantize(_D2), "prejuizo_compensado": usado.quantize(_D2),
                "base_calculo": base.quantize(_D2), "aliquota": ALIQUOTAS[cat], "imposto": imp,
                "prejuizo_a_compensar": novo.quantize(_D2)}
            linha["resultado_mes"] += r_op + r_ac + r_fu
            linha["resultado_opcoes_mes"] += r_op
            linha["imposto_devido"] += imp
        saida.append(linha)
    return saida


DARF_MINIMA = Decimal("10")  # Lei 9.430/1996, art. 68: valor menor soma ao dos meses seguintes


def apurar_darfs(linhas: list[dict], irrf: list[dict], mes: str, pagos: list[dict] = ()) -> dict[str, dict]:
    """DARF de cada mês até ``mes``: imposto apurado menos o IRRF das notas, mais o que ficou abaixo da DARF mínima.

    linhas: saída de apurar_ir. irrf: data, regime e valor retido. IN RFB 1585/2015, arts. 63 § 8º e 65 §§ 8º-9º: o retido
    abate o imposto do mês e a sobra vai para os meses seguintes do mesmo ano. Na virada do ano a sobra é zerada: é
    compensada na declaração anual (comum) ou restituída (day trade).
    pagos: mes e principal de cada DARF paga. O pago abate o devido do próprio mês; se faltar menos que a DARF mínima, a
    diferença soma ao mês seguinte. O pago a mais só é informado: não abate os meses seguintes (exige pedido à Receita).
    """
    por: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for i in irrf:
        por[(i["data"].strftime("%Y-%m"), _cat(i["regime"]))] += Decimal(i["valor"])
    imposto = {l["mes"]: l["imposto_devido"] for l in linhas}
    pago: dict[str, Decimal] = defaultdict(Decimal)
    for p in pagos:
        pago[p["mes"]] += Decimal(p["principal"])
    saldo = {c: Decimal(0) for c in CATEGORIAS}
    acumulado, ano, saida = Decimal(0), None, {}
    for m in sorted({x for x in {*imposto, *(k[0] for k in por), *pago, mes} if x <= mes}):
        if m[:4] != ano:
            ano, saldo = m[:4], {c: Decimal(0) for c in CATEGORIAS}
        resta, det = imposto.get(m, Decimal(0)), {}
        for c in reversed(CATEGORIAS):  # day trade primeiro, como no demonstrativo da declaração anual
            retido, anterior = por.get((m, c), Decimal(0)), saldo[c]
            usado = min(anterior + retido, resta)
            resta -= usado
            saldo[c] = anterior + retido - usado
            det[c] = {"retido": retido, "anterior": anterior, "abatido": usado, "a_compensar": saldo[c]}
        devido = acumulado + resta
        total = max(devido - pago[m], Decimal(0))
        d = {"irrf": det, "irrf_abatido": sum((x["abatido"] for x in det.values()), Decimal(0)), "imposto_liquido": resta,
             "acumulado_anterior": acumulado, "devido": devido, "pago": pago[m],
             "pago_a_mais": max(pago[m] - devido, Decimal(0)), "valor": total if total >= DARF_MINIMA else Decimal(0),
             "acumula": total if total < DARF_MINIMA else Decimal(0)}
        acumulado = d["acumula"]
        saida[m] = d
    return saida


def apurar_darf(linhas: list[dict], irrf: list[dict], mes: str, pagos: list[dict] = ()) -> dict:
    return apurar_darfs(linhas, irrf, mes, pagos)[mes]


def situacao_darf(d: dict, mes: str, hoje: date) -> str | None:
    """None = sem DARF no mês (nada devido ou abaixo do mínimo)."""
    if d["valor"]:
        if mes >= f"{hoje:%Y-%m}":
            return "andamento"  # o mês não fechou: o valor ainda muda
        return "vencida" if hoje > pagamentos_darf.vencimento(mes) else "a_pagar"
    return "paga" if d["pago"] else None


def resumo_darfs(darfs: dict[str, dict], pagos: list[dict], hoje: date) -> list[dict]:
    """Meses com DARF a pagar ou paga, do mais novo para o mais antigo, com os pagamentos de cada um."""
    saida = []
    for m, d in sorted(darfs.items(), reverse=True):
        if (sit := situacao_darf(d, m, hoje)) is None:
            continue
        ps = [p for p in pagos if p["mes"] == m]
        saida.append({"mes": m, "vencimento": pagamentos_darf.vencimento(m), "situacao": sit,
                      **{k: d[k] for k in ("devido", "pago", "valor", "acumula", "pago_a_mais")}, "pagamentos": ps,
                      # valor que o painel calculava no último pagamento, se mudou desde então
                      "calculado_antes": ps[-1]["valor_calculado"] if ps and ps[-1]["valor_calculado"] != d["devido"] else None})
    return saida


SQL_FECHADAS = """
SELECT v.id, v.serie, v.tipo, v.lado, v.regime, v.desfecho, v.data_desfecho, v.quantidade, v.resultado_tributavel,
       v.conferencia, a.vencimento, coalesce(v.strike, a.strike) AS strike
FROM cotacoes.vw_operacao_opcao v LEFT JOIN cotacoes.ativo a ON a.codigo = v.serie
WHERE v.desfecho IS NOT NULL ORDER BY v.data_desfecho, v.id
"""


def _fechadas(request: Request) -> tuple[list[dict], list[dict]]:
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(SQL_FECHADAS)
        todas = cur.fetchall()
    com = [o for o in todas if o["resultado_tributavel"] is not None]
    # sem resultado: dado a revisar, ou exercício de PUT vendida (custo vai para as ações, sem IR na opção)
    sem = [o for o in todas if o["resultado_tributavel"] is None]
    return com, sem


def _acoes_ir(request: Request) -> tuple[list[dict], list[dict]]:
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM cotacoes.acao_lancamento WHERE cancelado_em IS NULL")
        return resultados_acoes_ir(cur.fetchall())


SQL_OPCOES = """
SELECT v.id, coalesce(o.lote_origem_id, v.id) AS lote, v.serie, v.tipo, v.lado, v.regime, v.data_abertura, v.quantidade,
       v.premio_unitario, v.desfecho, v.data_desfecho, o.preco_encerramento_unitario, v.resultado_tributavel,
       coalesce(v.strike, a.strike) AS strike
FROM cotacoes.vw_operacao_opcao v JOIN cotacoes.operacao_opcao o ON o.id = v.id
LEFT JOIN cotacoes.ativo a ON a.codigo = v.serie
ORDER BY v.data_abertura, v.id
"""


def movimentos(opcoes: list[dict], lancs: list[dict], futuros: list[dict]) -> list[dict]:
    """Tudo o que foi negociado, por data: entradas e saídas de opções, compras e vendas de ações e minicontratos.

    Day trade ocupa uma linha só. Lote de opção encerrado em partes tem uma entrada, com a quantidade original.
    Saldo inicial de ações não é negociação e fica fora. resultado é None nas entradas.
    """
    saida, entradas = [], {}

    def mov(data, classe, papel, evento, regime, quantidade, preco, resultado=None, preco_saida=None, **extra):
        saida.append({"data": data, "classe": classe, "papel": papel, "evento": evento, "regime": regime,
                      "quantidade": quantidade, "preco": preco, "preco_saida": preco_saida, "resultado": resultado, **extra})

    for o in opcoes:
        dados = {"tipo": o["tipo"], "strike": o["strike"], "lado": o["lado"]}
        dt = o["regime"] == "Day trade" and o["data_desfecho"] == o["data_abertura"]
        if o["desfecho"] is not None:
            mov(o["data_desfecho"], "opcao", o["serie"], "Day trade" if dt else o["desfecho"], o["regime"], o["quantidade"],
                o["premio_unitario"], o["resultado_tributavel"], o["preco_encerramento_unitario"], **dados)
        if dt:
            continue
        if o["lote"] in entradas:
            entradas[o["lote"]]["quantidade"] += o["quantidade"]
        else:
            mov(o["data_abertura"], "opcao", o["serie"], "Abertura", o["regime"], o["quantidade"], o["premio_unitario"], **dados)
            entradas[o["lote"]] = saida[-1]
    vendas, _ = resultados_acoes_ir(lancs)
    feitos = {i: v for v in vendas for i in v["ids"]}
    for v in vendas:
        if v["regime"] == "Day trade":
            mov(v["data"], "acao", v["ativo"], "Day trade", v["regime"], v["quantidade"], v["preco_compra"], v["resultado"],
                v["preco_venda"])
    for l in lancs:
        v = feitos.get(l["id"])
        if l["tipo"] == "saldo_inicial" or l.get("cancelado_em") or (v and v["regime"] == "Day trade"):
            continue
        venda = l["tipo"] == "venda"
        mov(l["data"], "acao", l["ativo"], "Venda" if venda else "Compra", l.get("regime", "Comum"), l["quantidade"], l["preco"],
            v["resultado"] if v and not v["exercicio_opcao"] else None, exercicio_opcao=bool(l.get("exercicio_opcao")))
    for f in futuros:
        mov(f["data"], "futuro", f["contrato"], "Day trade", f["regime"], f["quantidade"], f["preco_compra"], f["resultado"],
            f["preco_venda"])
    return sorted(saida, key=lambda m: (m["data"], m["classe"], m["papel"]), reverse=True)


def _futuros_ir(request: Request) -> list[dict]:
    try:
        with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT id, data, contrato, regime, quantidade, preco_compra, preco_venda, resultado_bruto, taxas, "
                        "resultado_bruto - taxas AS resultado FROM cotacoes.futuro_operacao "
                        "WHERE cancelado_em IS NULL ORDER BY data, id")
            return cur.fetchall()
    except pgerr.UndefinedTable:  # banco ainda sem a sql/016
        return []


def _irrf(request: Request) -> list[dict]:
    from .nota_importacao import irrf_retido  # nota_importacao depende de módulos que importam este
    try:
        with request.app.state.pool.connection() as conn:
            return irrf_retido(conn)
    except (pgerr.UndefinedTable, pgerr.UndefinedColumn):  # banco ainda sem as migrações da nota
        return []


def _pagos(request: Request) -> list[dict]:
    with request.app.state.pool.connection() as conn:
        return pagamentos_darf.listar(conn)


def _vazio(cat: str, saldo: dict | None) -> dict:
    p = saldo[cat]["prejuizo_a_compensar"] if saldo else Decimal(0)
    z = Decimal(0)
    return {"resultado": z, "resultado_opcoes": z, "resultado_acoes": z, "resultado_futuros": z, "acoes_isento": z, "vendas_acoes": z,
            "prejuizo_anterior": p, "prejuizo_compensado": z, "base_calculo": z, "aliquota": ALIQUOTAS[cat],
            "imposto": z, "prejuizo_a_compensar": p}


@router.get("/ir")
def ir(request: Request, mes: Annotated[str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")] = None):
    """IR estimado do mês (default: mês corrente), considerando prejuízos de meses anteriores."""
    mes = mes or date.today().strftime("%Y-%m")
    com, sem = _fechadas(request)
    acoes, pend_acoes = _acoes_ir(request)
    futuros = _futuros_ir(request)
    # meses sem operação no meio também precisam existir para o saldo de prejuízo, mas ele só muda com operação
    todas = apurar_ir(com, acoes, futuros)
    linhas = [l for l in todas if l["mes"] <= mes]  # um mês só depende dos anteriores
    irrf, pagos, hoje = _irrf(request), _pagos(request), datetime.now(TZ).date()
    darfs = apurar_darfs(todas, irrf, max(mes, f"{hoje:%Y-%m}"), pagos)
    darf = darfs[mes] if mes in darfs else apurar_darf(linhas, irrf, mes, pagos)
    atual = next((l for l in linhas if l["mes"] == mes), None)
    if atual is None:
        saldo = linhas[-1]["categorias"] if linhas else None
        atual = {"mes": mes, "resultado_mes": Decimal(0), "resultado_opcoes_mes": Decimal(0),
                 "imposto_devido": Decimal(0), "categorias": {c: _vazio(c, saldo) for c in CATEGORIAS}}
    ops_mes = [o for o in com if o["data_desfecho"].strftime("%Y-%m") == mes]
    pend = [o for o in sem if o["data_desfecho"].strftime("%Y-%m") == mes]
    acoes_mes = [a for a in acoes if a["data"].strftime("%Y-%m") == mes]
    pend_acoes_mes = [a for a in pend_acoes if a["data"].strftime("%Y-%m") == mes]
    return {**atual, "operacoes": ops_mes, "sem_resultado": pend, "vendas_acoes": acoes_mes,
            "futuros": [f for f in futuros if f["data"].strftime("%Y-%m") == mes],
            "acoes_pendentes": pend_acoes_mes, "irrf": [i for i in irrf if i["data"].strftime("%Y-%m") == mes],
            "darf": {**darf, "codigo": pagamentos_darf.CODIGO, "competencia": mes,
                     "vencimento": pagamentos_darf.vencimento(mes), "situacao": situacao_darf(darf, mes, hoje)},
            "darfs": resumo_darfs(darfs, pagos, hoje),
            "aviso": "Estimativa (IN RFB 1585/2015). Ações, opções e minicontratos somam e compensam prejuízo "
                     "entre si: comum 15% (art. 64), day trade 20% só com day trade (art. 65). Lucro com ações comuns é isento se as vendas "
                     "de ações no mês não passam de R$ 20 mil (art. 59); opções não têm isenção. Venda de ações por "
                     "exercício conta no limite, mas o resultado fica na opção. IRRF: só o das notas importadas; a "
                     "sobra vale até dezembro e depois vai para a declaração anual. DARF abaixo de R$ 10 soma ao mês seguinte."}


@router.post("/darf/comprovante")
def darf_comprovante(req: pagamentos_darf.ComprovanteIn):
    """Lê o comprovante em PDF e devolve os campos para conferência. Não grava nada."""
    return pagamentos_darf.ler_pdf(req)


@router.post("/darf/pagamentos", status_code=201)
def darf_registrar(req: pagamentos_darf.PagamentoIn, request: Request):
    """Registra o pagamento junto com o valor calculado agora para o mês."""
    pagamentos_darf.conferir(req, datetime.now(TZ).date())
    linhas = apurar_ir(_fechadas(request)[0], _acoes_ir(request)[0], _futuros_ir(request))
    devido = apurar_darf(linhas, _irrf(request), req.competencia, _pagos(request))["devido"]
    with request.app.state.write_pool.connection() as conn:
        return pagamentos_darf.registrar(conn, req, devido)


@router.delete("/darf/pagamentos/{id_}")
def darf_excluir(id_: int, request: Request):
    with request.app.state.write_pool.connection() as conn:
        pagamentos_darf.excluir(conn, id_)
    return {"id": id_}


@router.get("/darf/pagamentos/{id_}/comprovante")
def darf_pdf(id_: int, request: Request):
    with request.app.state.pool.connection() as conn:
        pdf = pagamentos_darf.comprovante(conn, id_)
    return Response(pdf, media_type="application/pdf", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/historico")
def historico(request: Request):
    com, _ = _fechadas(request)
    acoes, _ = _acoes_ir(request)
    futuros = _futuros_ir(request)
    linhas = apurar_ir(com, acoes, futuros)
    acum = Decimal(0)
    itens = []
    for l in linhas:  # resultado/acumulado/swing/day = só opções (gráficos); IR = apuração com ações
        acum += l["resultado_opcoes_mes"]
        itens.append({"mes": l["mes"], "resultado_mes": l["resultado_opcoes_mes"], "acumulado": acum.quantize(_D2),
                      "imposto_devido": l["imposto_devido"], "resultado_acoes": sum(
                          (l["categorias"][c]["resultado_acoes"] for c in CATEGORIAS), Decimal(0)),
                      "resultado_futuros": sum((l["categorias"][c]["resultado_futuros"] for c in CATEGORIAS), Decimal(0)),
                      "swing": l["categorias"]["swing"]["resultado_opcoes"],
                      "day": l["categorias"]["day"]["resultado_opcoes"],
                      "operacoes": [o for o in com if o["data_desfecho"].strftime("%Y-%m") == l["mes"]]})
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""SELECT r.estrategia_id, r.nome, r.ativo_objeto, s.situacao, r.resultado_realizado, r.pernas_abertas,
                              r.pernas_encerradas, r.pernas_revisar, r.parcial, r.data_ultimo_desfecho
                       FROM cotacoes.vw_estrategia_resultado r
                       JOIN cotacoes.vw_estrategia_opcao s ON s.id = r.estrategia_id
                       ORDER BY r.data_ultimo_desfecho DESC NULLS LAST, r.estrategia_id DESC""")
        estrategias = cur.fetchall()
        cur.execute(SQL_OPCOES)
        opcoes = cur.fetchall()
        cur.execute("SELECT * FROM cotacoes.acao_lancamento WHERE cancelado_em IS NULL")
        lancs = cur.fetchall()
    return {"meses": itens, "estrategias": estrategias, "movimentos": movimentos(opcoes, lancs, futuros)}


SQL_ABERTAS = """
SELECT v.id, v.serie, v.tipo, v.lado, v.regime, v.data_abertura, v.quantidade, v.premio_unitario, v.taxas_totais,
       a.vencimento, coalesce(v.strike, a.strike) AS strike, o.estrategia_id, g.nome AS estrategia_nome
FROM cotacoes.vw_operacao_opcao v
JOIN cotacoes.operacao_opcao o ON o.id = v.id
LEFT JOIN cotacoes.estrategia_opcao g ON g.id = o.estrategia_id
LEFT JOIN cotacoes.ativo a ON a.codigo = v.serie
WHERE v.desfecho IS NULL ORDER BY v.data_abertura, v.id
"""
# última cotação da coleta intradiária; se houver fechamento externo de pregão mais novo (ou só ele), vale o fechamento,
# sem book e com o horário de referência às 18h do pregão
SQL_PRECOS = """
SELECT k.codigo, a.vencimento, a.strike AS strike_cadastro,
       CASE WHEN x.usar THEN f.fechamento ELSE c.ultimo END AS ultimo,
       CASE WHEN x.usar THEN x.fechado_em ELSE c.ultimo_negocio_em END AS ultimo_negocio_em,
       CASE WHEN x.usar THEN NULL ELSE c.oferta_compra END AS oferta_compra,
       CASE WHEN x.usar THEN NULL ELSE c.oferta_venda END AS oferta_venda,
       CASE WHEN x.usar THEN NULL ELSE c.volume_oferta_compra END AS volume_oferta_compra,
       CASE WHEN x.usar THEN NULL ELSE c.volume_oferta_venda END AS volume_oferta_venda,
       CASE WHEN x.usar THEN x.fechado_em ELSE c.intervalo_em END AS intervalo_em
FROM (SELECT DISTINCT unnest(%s::text[]) AS codigo) k
LEFT JOIN cotacoes.ativo a ON a.codigo = k.codigo
LEFT JOIN LATERAL (SELECT pregao, ultimo, ultimo_negocio_em, oferta_compra, oferta_venda, volume_oferta_compra,
                          volume_oferta_venda, intervalo_em FROM cotacoes.cotacao
                   WHERE ativo_id = a.id ORDER BY intervalo_em DESC LIMIT 1) c ON true
LEFT JOIN LATERAL (SELECT pregao, fechamento FROM cotacoes.cotacao_fechamento
                   WHERE codigo = k.codigo ORDER BY pregao DESC LIMIT 1) f ON true
CROSS JOIN LATERAL (SELECT f.pregao IS NOT NULL AND (c.pregao IS NULL OR f.pregao > c.pregao) AS usar,
                           (f.pregao + time '18:00') AT TIME ZONE 'America/Sao_Paulo' AS fechado_em) x
WHERE c.intervalo_em IS NOT NULL OR f.pregao IS NOT NULL
"""


def subjacente(serie: str, strike, candidatos: list[str], precos: dict, objeto: str | None = None) -> dict:
    """Ativo-objeto da série (explícito, ou pelo prefixo de 4 letras; havendo mais de um, o de preço mais próximo
    do strike), seu preço atual e a variação percentual em relação ao strike."""
    cands = [objeto] if objeto else [c for c in candidatos if c[:4] == serie[:4]]
    cands = [c for c in cands if preco_atual(precos.get(c)) is not None]
    if strike is not None and len(cands) > 1:
        cands.sort(key=lambda c: abs(preco_atual(precos[c]) - _dec(strike)))
    px = preco_atual(precos[cands[0]]) if cands else None
    var = _q((px / _dec(strike) - 1) * 100) if px is not None and strike else None
    return {"ativo_objeto": cands[0] if cands else objeto, "preco_ativo": px, "var_ativo_strike_pct": var}


def preco_atual(p: dict | None) -> Decimal | None:
    if not p:
        return None
    if p["ultimo"] is not None:
        return Decimal(p["ultimo"])
    if p["oferta_compra"] is not None and p["oferta_venda"] is not None:
        return (Decimal(p["oferta_compra"]) + Decimal(p["oferta_venda"])) / 2
    return None


def marcar(lado: str, qtd, premio, atual: Decimal | None) -> Decimal | None:
    """Resultado não realizado, antes de taxas: venda ganha se a opção cai; compra, se sobe."""
    if atual is None or premio is None:
        return None
    dif = Decimal(premio) - atual if lado == "Venda" else atual - Decimal(premio)
    return _q(Decimal(qtd) * dif)


SEM_COTACAO = "desmonte integral sem cotação suficiente"


def _dec(v) -> Decimal | None:
    return None if v is None else Decimal(str(v))


def analisar_perna(p: dict, preco: dict | None, lotes: list[dict]) -> dict:
    """Entrada, quantidade em aberto, resultado em aberto, saída estimada e realizado de uma perna."""
    exec_ok = p["qtd_executada"] is not None and p["preco_executado"] is not None
    entrada = _dec(p["preco_executado"] if exec_ok else p["premio_indicativo"])
    abertos = [l for l in lotes if l["desfecho"] is None]
    fechados = [l for l in lotes if l["desfecho"] is not None]
    if lotes:
        qtd = sum((_dec(l["quantidade"]) for l in abertos), Decimal(0))
    else:
        qtd = _dec(p["qtd_executada"] if exec_ok else p["qtd_planejada"])
    at = preco_atual(preco)
    ult = preco is not None and preco["ultimo"] is not None
    res = marcar(p["lado"], qtd, entrada, at) if qtd > 0 else Decimal("0.00")

    venda = p["lado"] == "Venda"
    fluxo_ent = _q(qtd * entrada * (1 if venda else -1))
    saida = {"lado_oferta": "ask" if venda else "bid", "preco": None, "volume": None, "ok": False,
             "motivo": None, "fluxo": None}
    if qtd == 0:
        saida |= {"ok": True, "fluxo": Decimal("0.00"), "motivo": "sem quantidade em aberto"}
    elif preco is None:
        saida["motivo"] = "sem cotação"
    else:
        px = _dec(preco["oferta_venda" if venda else "oferta_compra"])
        vol = _dec(preco["volume_oferta_venda" if venda else "volume_oferta_compra"])
        saida |= {"preco": px, "volume": vol}
        if px is None:
            saida["motivo"] = f"sem {saida['lado_oferta']}"
        elif vol is None:
            saida["motivo"] = f"volume do {saida['lado_oferta']} não informado"
        elif vol < qtd:
            saida["motivo"] = f"volume do {saida['lado_oferta']} ({vol:f}) menor que a quantidade ({qtd:f})"
        else:
            saida |= {"ok": True, "fluxo": _q(qtd * px * (-1 if venda else 1))}
    realizado = [l["resultado_tributavel"] for l in fechados]
    return {
        **{k: p[k] for k in ("lado", "tipo", "serie", "strike", "qtd_planejada", "qtd_executada", "preco_executado",
                             "premio_indicativo")},
        "vencimento": (preco or {}).get("vencimento"), "executada": exec_ok, "entrada_fonte": "executado" if exec_ok else "planejado",
        "preco_entrada": entrada, "qtd_aberta": qtd, "fluxo_entrada": fluxo_ent,
        "preco_atual": at, "preco_atual_fonte": None if at is None else ("Último negócio" if ult else "Média bid/ask"),
        "preco_atual_em": None if preco is None else (preco["ultimo_negocio_em"] if ult else preco["intervalo_em"]),
        "resultado_nao_realizado": res,
        "oferta_em": None if preco is None else preco["intervalo_em"], "saida": saida,
        "encerrada": bool(lotes) and not abertos,
        "realizado": _q(sum((Decimal(r) for r in realizado if r is not None), Decimal(0))) if fechados else None,
        "lotes_encerrados": len(fechados), "lotes_encerrados_sem_resultado": sum(1 for r in realizado if r is None)}


def analisar_estrategia(e: dict, pernas: list[dict], precos: dict, lotes: dict[int, list[dict]]) -> dict:
    legs = [analisar_perna(p, precos.get(p["serie"]), lotes.get(p["operacao_opcao_id"], [])
                           if p["operacao_opcao_id"] else []) for p in pernas]
    for l in legs:
        l["vencimento"] = l["vencimento"] or e["vencimento"]
    abertas = [l for l in legs if l["qtd_aberta"] > 0]
    n_exec = sum(1 for l in legs if l["executada"])
    base = "executada" if n_exec == len(legs) else "planejada" if n_exec == 0 else "mista"
    sem_preco = [l for l in abertas if l["resultado_nao_realizado"] is None]
    total = None if sem_preco else _q(sum((l["resultado_nao_realizado"] for l in abertas), Decimal(0)))
    rotulo = {"executada": "Resultado pelo preço executado",
              "planejada": "Simulação pela entrada planejada",
              "mista": "Estimado: pernas confirmadas e pendentes"}[base]
    fluxo_ent = _q(sum((l["fluxo_entrada"] for l in abertas), Decimal(0)))
    if not abertas:
        desmonte = {"disponivel": True, "fluxo_saida": Decimal("0.00"), "custo_liquido_saida": Decimal("0.00"),
                    "resultado": Decimal("0.00"), "captura_credito_pct": None, "intervalos_diferentes": False,
                    "pendencias": []}
    elif all(l["saida"]["ok"] for l in abertas):
        fs = _q(sum((l["saida"]["fluxo"] for l in abertas), Decimal(0)))
        res = _q(fluxo_ent + fs)
        desmonte = {"disponivel": True, "fluxo_saida": fs, "custo_liquido_saida": _q(-fs), "resultado": res,
                    "captura_credito_pct": _q(res / fluxo_ent * 100) if fluxo_ent > 0 else None,
                    "intervalos_diferentes": len({l["oferta_em"] for l in abertas}) > 1, "pendencias": []}
    else:
        desmonte = {"disponivel": False, "mensagem": SEM_COTACAO,
                    "pendencias": [f"{l['serie']}: {l['saida']['motivo']}" for l in abertas if not l["saida"]["ok"]]}
    fechadas = [l for l in legs if l["lotes_encerrados"]]
    realizado = {"resultado": _q(sum((l["realizado"] or 0 for l in fechadas), Decimal(0))) if fechadas else None,
                 "lotes": sum(l["lotes_encerrados"] for l in legs),
                 "sem_resultado": sum(l["lotes_encerrados_sem_resultado"] for l in legs),
                 "parcial": bool(fechadas) and bool(abertas)}
    return ({k: e[k] for k in ("id", "nome", "ativo_objeto", "vencimento", "data_entrada", "pernas",
                               "pernas_executadas", "credito_total", "risco_maximo", "ganho_maximo",
                               "equilibrio_inferior", "equilibrio_superior", "pop", "resultado_aberto")}
            | {"tipo_estrategia": e.get("tipo_estrategia"),
               "informado": {"resultado": e["resultado_aberto"], "registrado_em": e.get("atualizado_em")},
               "base_entrada": base, "estimado": base != "executada", "rotulo_base": rotulo,
               "resultado_marcado": total, "resultado_nao_realizado": total, "fluxo_entrada": fluxo_ent,
               "realizado": realizado, "desmonte": desmonte,
               "encerrada_integralmente": bool(legs) and not abertas, "pernas_detalhe": legs})


@router.get("/abertas")
def abertas(request: Request):
    """Lotes em aberto e estratégias em aberto, marcados a mercado pela última cotação da série."""
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(SQL_ABERTAS)
        simples = cur.fetchall()
        cur.execute("SELECT * FROM cotacoes.vw_estrategia_opcao WHERE situacao = 'Em aberto' ORDER BY vencimento, id")
        ests = cur.fetchall()
        pernas: dict[int, list[dict]] = {}
        if ests:
            cur.execute("SELECT id, atualizado_em FROM cotacoes.estrategia_opcao WHERE id = ANY(%s)",
                        ([e["id"] for e in ests],))
            atual = {r["id"]: r["atualizado_em"] for r in cur.fetchall()}
            for e in ests:
                e["atualizado_em"] = atual.get(e["id"])
            cur.execute("SELECT * FROM cotacoes.vw_estrategia_opcao_perna WHERE estrategia_id = ANY(%s) ORDER BY operacao_opcao_id",
                        ([e["id"] for e in ests],))
            for p in cur.fetchall():
                pernas.setdefault(p["estrategia_id"], []).append(p)
        ids_op = [p["operacao_opcao_id"] for ps in pernas.values() for p in ps if p["operacao_opcao_id"]]
        lotes: dict[int, list[dict]] = {}
        if ids_op:  # lote vinculado + partes encerradas dele (lote_origem_id)
            cur.execute("SELECT * FROM cotacoes.vw_operacao_opcao WHERE id = ANY(%s) OR lote_origem_id = ANY(%s)",
                        (ids_op, ids_op))
            for r in cur.fetchall():
                lotes.setdefault(r["lote_origem_id"] or r["id"], []).append(r)
        cur.execute("SELECT codigo FROM cotacoes.ativo WHERE strike IS NULL")
        candidatos = [r["codigo"] for r in cur.fetchall()]
        series = {o["serie"] for o in simples} | {p["serie"] for ps in pernas.values() for p in ps} | set(candidatos)
        cur.execute(SQL_PRECOS, (list(series),)) if series else None
        precos = {r["codigo"]: r for r in cur.fetchall()} if series else {}

    ja_em_estrategia = {p["operacao_opcao_id"] for ps in pernas.values() for p in ps if p["operacao_opcao_id"]}
    ids_est = {e["id"] for e in ests}
    itens_simples = []
    for o in simples:
        pr = precos.get(o["serie"])
        at = preco_atual(pr)
        itens_simples.append({**o, "preco_atual": at, "cotacao_em": pr["intervalo_em"] if pr else None,
                              "resultado_nao_realizado": marcar(o["lado"], o["quantidade"], o["premio_unitario"], at),
                              "em_estrategia": o["estrategia_id"] in ids_est,
                              "ex_estrategia": o["estrategia_nome"] if o["estrategia_id"] not in ids_est else None,
                              **subjacente(o["serie"], o["strike"], candidatos, precos)})
    itens_est = [analisar_estrategia(e, pernas.get(e["id"], []), precos, lotes) for e in ests]
    for ie in itens_est:
        for l in ie["pernas_detalhe"]:
            l |= subjacente(l["serie"], l["strike"] if l["strike"] is not None else precos.get(l["serie"], {}).get("strike_cadastro"),
                            candidatos, precos, ie["ativo_objeto"])
    soma = sum([i["resultado_nao_realizado"] for i in itens_simples if i["resultado_nao_realizado"] is not None
                and not i["em_estrategia"]] +
               [i["resultado_marcado"] for i in itens_est if i["resultado_marcado"] is not None], Decimal(0))
    return {"simples": itens_simples, "estrategias": itens_est, "total_nao_realizado": _q(soma),
            "aviso": "Marcação pela última cotação (ou média bid/ask); antes de taxas."}


@router.post("/precos/atualizar")
def precos_atualizar(request: Request, limite: Annotated[int | None, Query(ge=1, le=200)] = None, simular: bool = False):
    """Busca o fechamento na Mais Retorno, só das opções sem preço na coleta."""
    try:
        return atualizar_precos(request.app.state.write_pool.connection, limite, simular)
    except MaisRetornoError as e:
        raise HTTPException(502, str(e))  # 503 desconecta a tela


@router.get("/cadastro-opcoes")
def cadastro_opcoes(request: Request):
    """Opções sem strike ou vencimento e o pregão do arquivo da B3 que as completa."""
    return {"itens": b3_cotahist.pendentes(request.app.state.pool.connection, datetime.now(TZ).date())}


@router.post("/cadastro-opcoes/b3")
async def cadastro_opcoes_b3(request: Request):
    """Completa strike e vencimento com o arquivo de cotações históricas da B3 (ZIP ou TXT), baixado pela pessoa."""
    bruto = await request.body()
    if not bruto:
        raise HTTPException(422, "arquivo vazio")
    if len(bruto) > b3_cotahist.MAX_UPLOAD:
        raise HTTPException(413, "arquivo grande demais")
    try:  # leitura e gravação fora do event loop, para não travar as outras telas
        return await run_in_threadpool(b3_cotahist.importar, request.app.state.write_pool.connection, bruto,
                                       datetime.now(TZ).date())
    except b3_cotahist.B3Error as e:
        raise HTTPException(422, str(e))
