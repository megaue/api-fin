"""Regras de negócio da margem (sem banco): escolha de datas, equivalências, simulação e envelope."""
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from .margem import METODO, MargemError, Posicao, calcular

VERSAO_CALCULO = "margem-proxy_hp2-1.2"
MAX_DEFASAGEM_PREGOES = 1


def pregoes_entre(de: date, ate: date) -> int:
    """Dias úteis (seg–sex) em (de, ate]. Feriados não são considerados (aproximação)."""
    n, d = 0, de
    while d < ate:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def escolher_data(datas: list[date], data_posicao: date) -> tuple[date, Optional[dict]]:
    """Maior data-base ≤ data da posição; aviso ``parametros_defasados`` se defasagem > 1 pregão."""
    candidatas = [d for d in datas if d <= data_posicao]
    if not candidatas:
        raise MargemError(f"sem parâmetros de margem até {data_posicao}")
    d = max(candidatas)
    atraso = pregoes_entre(d, data_posicao)
    aviso = None
    if atraso > MAX_DEFASAGEM_PREGOES:
        aviso = {"codigo": "parametros_defasados", "data_base": d.isoformat(),
                 "data_posicao": data_posicao.isoformat(), "defasagem_pregoes": atraso,
                 "mensagem": f"MT desatualizado: data-base {d:%d/%m/%Y} ({atraso} pregões antes da posição)."}
    return d, aviso


def resolver_b3(app: str, equivalencias: list[dict], data: date) -> str:
    """Código B3 por equivalência com validade ativa em ``data``; sem correspondência = erro."""
    ativas = [e for e in equivalencias if e["app"] == app and e["valido_de"] <= data
              and (e["valido_ate"] is None or e["valido_ate"] >= data)]
    if not ativas:
        raise MargemError(f"sem equivalência ativa: {app}")
    if len({e["b3"] for e in ativas}) > 1:
        raise MargemError(f"equivalência ambígua: {app}")
    return ativas[0]["b3"]


def resolver_b3_ou_app(app: str, equivalencias: list[dict], data: date) -> str:
    """Como ``resolver_b3``, mas sem equivalência ativa usa o próprio código do app (ambígua continua erro)."""
    if not any(e["app"] == app and e["valido_de"] <= data and (e["valido_ate"] is None or e["valido_ate"] >= data)
               for e in equivalencias):
        return app
    return resolver_b3(app, equivalencias, data)


def aplicar_alteracoes(opcoes: dict[str, int], alteracoes: list[dict]) -> dict[str, int]:
    """Cópia das opções (código do app -> quantidade líquida) com ``delta_qtd`` somado; zeradas saem."""
    novo = dict(opcoes)
    for a in alteracoes:
        t = a["ticker"].upper()
        novo[t] = novo.get(t, 0) + int(a["delta_qtd"])
    return {k: v for k, v in novo.items() if v != 0}


def montar_posicoes(opcoes: dict[str, int], garantias: dict[str, int], estrategias: dict[str, int],
                    equivalencias: list[dict], data: date) -> list[Posicao]:
    """Resolve códigos do app para B3. ``estrategias``: código do app -> id (perna fora de R).

    Sem equivalência ativa vale o próprio código do app; se ele não estiver no MT, ``calcular`` o lista em ausentes.
    """
    out = []
    for cod, q in sorted(opcoes.items()):
        out.append(Posicao(resolver_b3_ou_app(cod, equivalencias, data), q, "opcao", estrategias.get(cod)))
    for cod, q in sorted(garantias.items()):
        out.append(Posicao(resolver_b3_ou_app(cod, equivalencias, data), q, "garantia"))
    return out


def _alertas(res: dict, aviso: Optional[dict]) -> list[dict]:
    a = [{"codigo": "estimativa_experimental", "mensagem": "Método proxy_hp2 não é o cálculo oficial da B3."}]
    if aviso:
        a.append(aviso)
    if res["excluidas_estrategia"]:
        a.append({"codigo": "travas_fora_do_calculo",
                  "ativos": sorted({e["codigo"] for e in res["excluidas_estrategia"]}),
                  "mensagem": "Pernas de estratégias ficaram fora de R (sem compensação de travas)."})
    if res.get("ausentes_mt"):
        a.append({"codigo": "ausentes_no_mt", "ativos": sorted(e["codigo"] for e in res["ausentes_mt"]),
                  "mensagem": "Fora do cálculo por falta de dados utilizáveis no MT importado (arquivo desatualizado, "
                              "falta de equivalência ou código repetido no arquivo com valores divergentes?): "
                              + ", ".join(sorted(e["codigo"] for e in res["ausentes_mt"])) + "."})
    if not res["liquidez_modelada"]:
        a.append({"codigo": "liquidez_nao_modelada", "mensagem": "L = 0."})
    return a


def calcular_conta(opcoes, garantias, estrategias, equivalencias, mt: dict, limites: dict,
                   data_posicao: date, data_mt: date, aviso: Optional[dict] = None) -> dict:
    """Cálculo completo de uma carteira (app) no envelope da API."""
    # equivalências valem na data da posição: um MT antigo não invalida as cadastradas depois da data-base dele
    pos = montar_posicoes(opcoes, garantias, estrategias, equivalencias, data_posicao)
    res = calcular(pos, mt, {k: v["limite"] if isinstance(v, dict) else v for k, v in limites.items()},
                   ignorar_ausentes=True)
    return {
        "estado": "defasado" if aviso else "ok",
        "metodo": METODO, "versao_calculo": VERSAO_CALCULO, "moeda": "BRL",
        "data_posicao": data_posicao.isoformat(), "data_base_mt": data_mt.isoformat(),
        "cobertura": {"opcoes": len(res["opcoes"]), "garantias": len(res["garantias"]),
                      "excluidas_estrategia": len(res["excluidas_estrategia"]),
                      "ausentes_mt": len(res["ausentes_mt"])},
        "hipoteses": ["horizonte holdingDay 2", "sem compensação de travas", "L = 0",
                      "limite residual = limite mensal publicado"],
        "alertas": _alertas(res, aviso),
        **res,
    }


def diferenca(antes: dict, depois: dict) -> dict:
    campos = ("R", "G", "L", "S", "aporte", "excedente")
    return {c: str(Decimal(depois[c]) - Decimal(antes[c])) for c in campos}
