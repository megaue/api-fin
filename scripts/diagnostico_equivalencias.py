"""Diagnóstico SÓ LEITURA das séries/garantias que impedem a margem estimada (transação read-only).

Uso: .venv/bin/python scripts/diagnostico_equivalencias.py
"""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import psycopg
from psycopg.rows import dict_row

from app.config import settings
from app import margem_dados as dados
from app.margem_rotas import CONTA


def ativas(equiv, app, d):
    return [e for e in equiv if e["app"] == app and e["valido_de"] <= d and (e["valido_ate"] is None or e["valido_ate"] >= d)]


with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
    conn.read_only = True
    with conn.cursor() as cur:
        hoje = date.today()
        datas = [d for d in dados.datas_mt(cur) if d <= hoje]
        data_mt = max(datas) if datas else None
        mt, _ = dados.carregar_mt(cur, data_mt) if data_mt else ({}, {})
        equiv = dados.carregar_equivalencias(cur)
        opcoes, estr = dados.carregar_opcoes(cur)
        garantias = dados.carregar_garantias(cur, CONTA, hoje)
        print(f"hoje={hoje} data_base_MT={data_mt} instrumentos_MT={len(mt)} equivalencias={len(equiv)}")
        print(f"series abertas={len(opcoes)} garantias={len(garantias)}\n")
        problemas = 0
        itens = [(c, q, "opcao") for c, q in sorted(opcoes.items())] + [(c, q, "garantia") for c, q in sorted(garantias.items())]
        for cod, q, tipo in itens:
            msgs = []
            todas = [e for e in equiv if e["app"] == cod]
            a_mt = ativas(equiv, cod, data_mt) if data_mt else []
            a_hoje = ativas(equiv, cod, hoje)
            if not todas:
                msgs.append("SEM equivalência cadastrada" + (f" (sugestão id_mt: {mt[cod].id})" if cod in mt else ""))
            elif not a_mt:
                vals = ", ".join(f"{e['b3']} de {e['valido_de']} até {e['valido_ate'] or '—'}" for e in todas)
                msgs.append(f"equivalência fora da validade na data-base do MT ({data_mt})" +
                            (" — mas ativa hoje, por isso o aviso ⚠️🔗 não aparece" if a_hoje else "") + f": {vals}")
            elif len({e["b3"] for e in a_mt}) > 1:
                msgs.append("AMBÍGUA: " + ", ".join(f"{e['b3']} (desde {e['valido_de']})" for e in a_mt))
            else:
                b3 = a_mt[0]["b3"]
                ins = mt.get(b3)
                if ins is None:
                    msgs.append(f"código B3 {b3} não existe no MT de {data_mt}")
                elif tipo == "opcao" and estr.get(cod) is None:
                    campo = ins.compra if q > 0 else ins.venda
                    if campo is None:
                        msgs.append(f"campo de risco vazio no MT para {b3} ({'compra' if q > 0 else 'venda'})")
                elif tipo == "garantia" and (ins.cred_phi1 is None or ins.cred_phi1 != ins.cred_phi2):
                    msgs.append(f"crédito phi1/phi2 vazio ou diferente para {b3}")
            if msgs:
                problemas += 1
                print(f"- {cod} [{tipo}, qtd {q}{', estratégia ' + str(estr[cod]) if cod in estr else ''}]: " + "; ".join(msgs))
        print(f"\n{problemas} item(ns) com problema.")
