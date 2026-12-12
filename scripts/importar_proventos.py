#!/usr/bin/env python3
"""Importa proventos de um CSV (;) para o painel via POST /painel/api/lancamentos/proventos.

Por padrão é DRY-RUN (só mostra). Use --aplicar para gravar.
Reexecutar é seguro: a Idempotency-Key é derivada do conteúdo de cada linha.

Token: variável PAINEL_TOKEN (nunca como argumento nem impresso).
Ex.: PAINEL_TOKEN=$(cat ~/Downloads/painel-token.txt) python scripts/importar_proventos.py scripts/proventos_2026.csv --url http://localhost:8000 --aplicar
"""
import argparse, csv, hashlib, json, os, sys, urllib.request, urllib.error
from datetime import datetime
from decimal import Decimal

TIPOS = {"dividendos": "dividendo", "dividendo": "dividendo", "rend. trib.": "dividendo",
         "jscp": "jcp", "jcp": "jcp", "aluguel": "aluguel"}


def dec(s): return Decimal(s.strip().replace("R$", "").replace(".", "").replace(",", "."))


def linhas(caminho):
    with open(caminho, encoding="utf-8", newline="") as f:
        for n, r in enumerate(csv.DictReader(f, delimiter=";"), start=2):
            bruto, liq = dec(r["bruto"]), dec(r["liquido"])
            origem = r["tipo_origem"].strip()
            yield {
                "data": datetime.strptime(r["data_pagamento"].strip(), "%d/%m/%Y").date().isoformat(),
                "ativo": r["ativo"].strip().upper(),
                "tipo": TIPOS[origem.lower()],
                "valor_bruto": str(bruto),
                "ir": str(bruto - liq),
                "observacao": f"importado: {origem}; data com {r['data_com'].strip()}; qtd {r['quantidade'].strip()}",
            }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--aplicar", action="store_true", help="grava de fato (padrão: dry-run)")
    a = ap.parse_args()
    itens = list(linhas(a.csv))
    tb = sum(Decimal(i["valor_bruto"]) for i in itens); ti = sum(Decimal(i["ir"]) for i in itens)
    for i in itens:
        print(f"{i['data']} {i['ativo']:6} {i['tipo']:9} bruto={i['valor_bruto']:>8} ir={i['ir']:>6}")
    print(f"{len(itens)} linhas | bruto={tb} ir={ti} liquido={tb - ti}")
    if not a.aplicar:
        print("DRY-RUN: nada foi gravado (use --aplicar)."); return 0
    tok = os.environ.get("PAINEL_TOKEN")
    if not tok:
        print("Defina PAINEL_TOKEN no ambiente.", file=sys.stderr); return 2
    erros = 0
    for i in itens:
        chave = "prov-" + hashlib.sha256(json.dumps(i, sort_keys=True).encode()).hexdigest()[:32]
        req = urllib.request.Request(a.url.rstrip("/") + "/painel/api/lancamentos/proventos",
                                     data=json.dumps({**i, "valor_bruto": float(i["valor_bruto"]), "ir": float(i["ir"])}).encode(),
                                     method="POST", headers={"Authorization": "Bearer " + tok,
                                     "Content-Type": "application/json", "Idempotency-Key": chave})
        try:
            with urllib.request.urlopen(req) as r:
                print("OK ", r.status, i["ativo"], i["data"])
        except urllib.error.HTTPError as e:
            erros += 1; print("ERRO", e.code, i["ativo"], i["data"], e.read().decode()[:200])
    return 1 if erros else 0


if __name__ == "__main__":
    sys.exit(main())
