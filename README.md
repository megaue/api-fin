# API de Cotações

FastAPI + PostgreSQL (schema `cotacoes`: `ativo`, `cotacao`). Conexão somente leitura.

## Rodar
    python3 -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt
    cp .env.example .env   # preencha DATABASE_URL
    uvicorn app.main:app --reload
    pytest

Docs interativas em `/docs`.

## POST /cotacoes
`periodo` aceita `{"ultimos_minutos": 60}` ou `{"inicio": ..., "fim": ...}` (ISO 8601 com fuso, limites inclusivos sobre `intervalo_em`).

- Para opções (ex.: `PETRX429`) a resposta inclui também o ativo-objeto (`PETR4`), derivado de `ativo.nome`.
- `sem_cotacao`: códigos pedidos sem cotação no período (ou inexistentes).
- `book` é sempre `null` (não existe no banco ainda).
- Horários saem em America/Sao_Paulo.

## POST /v1/monitoramento-opcoes/analises
Headers: `Authorization: Bearer <API_TOKEN>`, `Idempotency-Key`, `Content-Type: application/json`.

- `201` + `{id_analise, criado_em}` na primeira gravação; `200` com o mesmo id no reenvio idêntico; `409` se a chave já existe com conteúdo diferente; `401` sem token válido; `422` validação.
- Conteúdo "idêntico" = mesmo JSON semanticamente (ordem das chaves, `180.0` vs `180.00` e fuso equivalente não contam).
- `status`: `estimativa` (exige fluxo de saída, resultado = montagem + saída e preço/fonte/horário em todas as pontas) ou `dados_insuficientes` (fluxo de saída e resultado devem ser `null`).
- Tabelas: `sql/001_analise.sql` (`analise`, `analise_operacao`, `analise_ponta`). Aplicar com `psql -f`.
- Testes de integração gravam no banco configurado (chaves `teste-*`, removidas ao final).

## Documentação

- Guia de integração (endpoints, exemplos, erros): [docs/API.md](docs/API.md)

## Painel web

`GET /painel` serve a tela (abas: operações abertas com resultado, IR estimado do mês com compensação de prejuízo,
histórico mensal com gráfico). Os dados vêm de `/painel/api/{abertas,ir,historico}`, protegidos por Bearer com
`PAINEL_TOKEN` (distinto de `API_TOKEN`; vazio = painel desativado). O IR é estimativa: swing 15%, day trade 20%,
sem isenção dos R$ 20 mil, prejuízo compensa só na mesma categoria, DARF 6015, IRRF não considerado.
