"""Painel web: operações abertas (simples e estratégias), IR do mês e histórico.

Protegido por token próprio (PAINEL_TOKEN), distinto do API_TOKEN do integrador.
Os valores de IR são ESTIMATIVA gerencial; não substituem apuração contábil.
"""
import hmac
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row

from .config import settings

_bearer = HTTPBearer(auto_error=False)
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
def painel_html():
    return HTMLResponse(_HTML.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


def _q(v) -> Decimal:
    return Decimal(v).quantize(_D2, ROUND_HALF_UP)


def apurar_ir(ops: list[dict]) -> list[dict]:
    """Apuração mensal por categoria (swing / day trade), com compensação de prejuízo.

    ops: dicts com data_desfecho, regime, resultado_tributavel (já líquido de taxas).
    Prejuízo só compensa na mesma categoria e é levado para meses seguintes.
    Retorna uma linha por mês com o detalhe por categoria.
    """
    por: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    meses = set()
    for o in ops:
        mes = o["data_desfecho"].strftime("%Y-%m")
        cat = "day" if o["regime"] == "Day trade" else "swing"
        por[(mes, cat)] += Decimal(o["resultado_tributavel"])
        meses.add(mes)
    saldo = {"swing": Decimal(0), "day": Decimal(0)}  # prejuízo acumulado a compensar (>= 0)
    saida = []
    for mes in sorted(meses):
        linha = {"mes": mes, "categorias": {}, "resultado_mes": Decimal(0), "imposto_devido": Decimal(0)}
        for cat in ("swing", "day"):
            res = por.get((mes, cat), Decimal(0)).quantize(_D2)
            ant = saldo[cat]
            if res < 0:
                usado, base, novo = Decimal(0), Decimal(0), ant - res
            else:
                usado = min(ant, res)
                base, novo = res - usado, ant - usado
            imp = (base * ALIQUOTAS[cat]).quantize(_D2, ROUND_HALF_UP)
            saldo[cat] = novo
            linha["categorias"][cat] = {
                "resultado": res, "prejuizo_anterior": ant.quantize(_D2), "prejuizo_compensado": usado.quantize(_D2),
                "base_calculo": base.quantize(_D2), "aliquota": ALIQUOTAS[cat], "imposto": imp,
                "prejuizo_a_compensar": novo.quantize(_D2)}
            linha["resultado_mes"] += res
            linha["imposto_devido"] += imp
        linha["resultado_mes"] = linha["resultado_mes"].quantize(_D2)
        saida.append(linha)
    return saida


SQL_FECHADAS = """
SELECT id, serie, tipo, lado, regime, desfecho, data_desfecho, quantidade, resultado_tributavel, conferencia
FROM cotacoes.vw_operacao_opcao WHERE desfecho IS NOT NULL ORDER BY data_desfecho, id
"""


def _fechadas(request: Request) -> tuple[list[dict], list[dict]]:
    with request.app.state.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(SQL_FECHADAS)
        todas = cur.fetchall()
    com = [o for o in todas if o["resultado_tributavel"] is not None]
    # sem resultado: dado a revisar, ou exercício de PUT vendida (custo vai para as ações, sem IR na opção)
    sem = [o for o in todas if o["resultado_tributavel"] is None]
    return com, sem


@router.get("/ir")
def ir(request: Request, mes: Annotated[str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")] = None):
    """IR estimado do mês (default: mês corrente), considerando prejuízos de meses anteriores."""
    mes = mes or date.today().strftime("%Y-%m")
    com, sem = _fechadas(request)
    # meses sem operação no meio também precisam existir para o saldo de prejuízo, mas ele só muda com operação
    linhas = apurar_ir([o for o in com if o["data_desfecho"].strftime("%Y-%m") <= mes])
    atual = next((l for l in linhas if l["mes"] == mes), None)
    if atual is None:
        saldo = linhas[-1]["categorias"] if linhas else None
        atual = {"mes": mes, "resultado_mes": Decimal(0), "imposto_devido": Decimal(0), "categorias": {
            c: {"resultado": Decimal(0), "prejuizo_anterior": saldo[c]["prejuizo_a_compensar"] if saldo else Decimal(0),
                "prejuizo_compensado": Decimal(0), "base_calculo": Decimal(0), "aliquota": ALIQUOTAS[c],
                "imposto": Decimal(0), "prejuizo_a_compensar": saldo[c]["prejuizo_a_compensar"] if saldo else Decimal(0)}
            for c in ("swing", "day")}}
    ops_mes = [o for o in com if o["data_desfecho"].strftime("%Y-%m") == mes]
    pend = [o for o in sem if o["data_desfecho"].strftime("%Y-%m") == mes]
    ano, m = int(mes[:4]), int(mes[5:])
    vence = f"{ano + (m == 12)}-{(m % 12) + 1:02d}"
    return {**atual, "operacoes": ops_mes, "sem_resultado": pend, "darf": {"codigo": 6015, "competencia": mes,
            "vencimento": f"último dia útil de {vence}"},
            "aviso": "Estimativa. Opções: 15% swing / 20% day trade, sem isenção dos R$ 20 mil; prejuízo compensa só "
                     "na mesma categoria. IRRF (dedo-duro) não considerado."}


@router.get("/historico")
def historico(request: Request):
    com, _ = _fechadas(request)
    linhas = apurar_ir(com)
    acum = Decimal(0)
    itens = []
    for l in linhas:
        acum += l["resultado_mes"]
        itens.append({"mes": l["mes"], "resultado_mes": l["resultado_mes"], "acumulado": acum.quantize(_D2),
                      "imposto_devido": l["imposto_devido"],
                      "swing": l["categorias"]["swing"]["resultado"], "day": l["categorias"]["day"]["resultado"],
                      "operacoes": sum(1 for o in com if o["data_desfecho"].strftime("%Y-%m") == l["mes"])})
    return {"meses": itens}


SQL_ABERTAS = """
SELECT id, serie, tipo, lado, regime, data_abertura, quantidade, premio_unitario, taxas_totais
FROM cotacoes.vw_operacao_opcao WHERE desfecho IS NULL ORDER BY data_abertura, id
"""
SQL_PRECOS = """
SELECT a.codigo, c.ultimo, c.oferta_compra, c.oferta_venda, c.intervalo_em
FROM cotacoes.ativo a
JOIN LATERAL (SELECT ultimo, oferta_compra, oferta_venda, intervalo_em FROM cotacoes.cotacao
              WHERE ativo_id = a.id ORDER BY intervalo_em DESC LIMIT 1) c ON true
WHERE a.codigo = ANY(%s)
"""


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
            cur.execute("SELECT * FROM cotacoes.estrategia_opcao_perna WHERE estrategia_id = ANY(%s) ORDER BY id",
                        ([e["id"] for e in ests],))
            for p in cur.fetchall():
                pernas.setdefault(p["estrategia_id"], []).append(p)
        series = {o["serie"] for o in simples} | {p["serie"] for ps in pernas.values() for p in ps}
        cur.execute(SQL_PRECOS, (list(series),)) if series else None
        precos = {r["codigo"]: r for r in cur.fetchall()} if series else {}

    ja_em_estrategia = {p["operacao_opcao_id"] for ps in pernas.values() for p in ps if p["operacao_opcao_id"]}
    itens_simples = []
    for o in simples:
        pr = precos.get(o["serie"])
        at = preco_atual(pr)
        itens_simples.append({**o, "preco_atual": at, "cotacao_em": pr["intervalo_em"] if pr else None,
                              "resultado_nao_realizado": marcar(o["lado"], o["quantidade"], o["premio_unitario"], at),
                              "em_estrategia": o["id"] in ja_em_estrategia})
    itens_est = []
    for e in ests:
        legs, total, completo = [], Decimal(0), True
        for p in pernas.get(e["id"], []):
            exec_ok = p["qtd_executada"] is not None and p["preco_executado"] is not None
            at = preco_atual(precos.get(p["serie"]))
            r = marcar(p["lado"], p["qtd_executada"], p["preco_executado"], at) if exec_ok else None
            if exec_ok and r is not None:
                total += r
            elif exec_ok:
                completo = False
            legs.append({**{k: p[k] for k in ("lado", "tipo", "serie", "strike", "qtd_planejada", "qtd_executada",
                                              "preco_executado", "premio_indicativo")},
                         "preco_atual": at, "resultado_nao_realizado": r, "executada": exec_ok})
        executadas = sum(1 for l in legs if l["executada"])
        marcado = _q(total) if executadas and completo else None
        itens_est.append({k: e[k] for k in ("id", "nome", "ativo_objeto", "vencimento", "data_entrada", "pernas",
                                            "pernas_executadas", "credito_total", "risco_maximo", "ganho_maximo",
                                            "equilibrio_inferior", "equilibrio_superior", "pop", "resultado_aberto")}
                          | {"resultado_marcado": marcado, "pernas_detalhe": legs})
    soma = sum([i["resultado_nao_realizado"] for i in itens_simples if i["resultado_nao_realizado"] is not None
                and not i["em_estrategia"]] +
               [i["resultado_marcado"] for i in itens_est if i["resultado_marcado"] is not None], Decimal(0))
    return {"simples": itens_simples, "estrategias": itens_est, "total_nao_realizado": _q(soma),
            "aviso": "Marcação pela última cotação (ou média bid/ask); antes de taxas."}
