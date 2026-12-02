# api-fin — Guia de integração

API REST (JSON) com três endpoints. Documentação interativa (Swagger) em `GET /docs` e contrato OpenAPI em `GET /openapi.json`.

| Item | Valor |
|---|---|
| Base URL | `https://api-fin-homolog.megaue.com.br` (homologação; outros ambientes informados pelo DevOps) |
| Formato | `Content-Type: application/json`, UTF-8 |
| Datas/horas | ISO 8601 **com fuso** (ex.: `2026-12-02T17:10:00-03:00`). Respostas vêm em `America/Sao_Paulo` (-03:00) |
| Números | Decimais. Envie como número JSON (`180.00`); não use string |
| Autenticação | `Authorization: Bearer <token>` — **somente** em `/v1/...` |

O token é entregue por canal seguro (não por e-mail/chat aberto, nunca em repositório). Cada ambiente tem o seu.

---

## 1. `GET /health`

Verifica se o serviço está de pé. Sem autenticação.

```
200 OK
{"status": "ok"}
```

---

## 2. `POST /cotacoes`

Consulta cotações por código de ativo. Sem autenticação (restrinja por rede).

### Request

```json
{
  "codigos": ["PETR4", "PETRX429"],
  "periodo": { "ultimos_minutos": 60 }
}
```

`periodo` aceita **uma** das formas:

- `{"ultimos_minutos": 60}`
- `{"inicio": "2026-12-02T10:00:00-03:00", "fim": "2026-12-02T17:00:00-03:00"}`

| Campo | Regra |
|---|---|
| `codigos` | lista de códigos; máx. **200** |
| `periodo` | janela máx. **31 dias**; informar as duas formas ou nenhuma → 422 |

### Response `200`

```json
{
  "periodo": { "inicio": "2026-12-02T16:10:00-03:00", "fim": "2026-12-02T17:10:00-03:00" },
  "cotacoes": [
    {
      "codigo": "PETR4",
      "pregao": "2026-12-02",
      "intervalo_em": "2026-12-02T17:10:00-03:00",
      "arquivo_salvo_em": "2026-12-02T17:09:48.128-03:00",
      "ultimo_negocio_em": "2026-12-02T17:09:46-03:00",
      "ultimo": 41.86,
      "negocios": 41316,
      "book": null
    }
  ],
  "sem_cotacao": ["XXXX1"]
}
```

- `cotacoes`: um item por intervalo disponível de cada código, em ordem cronológica.
- `sem_cotacao`: códigos pedidos sem nenhuma cotação no período (não é erro).
- `book` é reservado (hoje sempre `null`).

### Erros

| Status | Quando |
|---|---|
| 422 | corpo inválido, `periodo` ambíguo/vazio, mais de 200 códigos, janela > 31 dias |

---

## 3. `POST /v1/monitoramento-opcoes/analises`

O agendador envia, a cada execução, todas as posições analisadas. A API grava o resultado (incluindo horário e fonte do preço de saída) e, ao gravar uma análise **nova**, dispara um e-mail de aviso (efeito colateral assíncrono; falha de e-mail **não** altera a resposta).

### Cabeçalhos

| Cabeçalho | Obrigatório | Descrição |
|---|---|---|
| `Authorization` | sim | `Bearer <token>` |
| `Content-Type` | sim | `application/json` |
| `Idempotency-Key` | sim | 1–200 caracteres. Identifica a execução, ex.: `opcoes-2026-12-02T17:10:00-03:00` |

### Corpo

```json
{
  "periodo": {
    "inicio": "2026-12-02T16:10:00-03:00",
    "fim": "2026-12-02T17:10:00-03:00"
  },
  "moeda": "BRL",
  "comentario_analise": "Resumo:\nMercado volátil.\n\n- PETRX429 perto do strike\n- Rever amanhã",
  "operacoes": [
    {
      "id_operacao": "PETRX429-venda-2026-11-30",
      "status": "estimativa",
      "fluxo_montagem": 180.00,
      "fluxo_saida_estimado": -160.00,
      "resultado_bruto_estimado": 20.00,
      "pontas": [
        {
          "codigo": "PETRX429",
          "lado_saida": "compra",
          "quantidade": 200,
          "preco_saida_unitario": 0.80,
          "fonte_preco_saida": "ultimo_negocio",
          "preco_saida_em": "2026-12-02T17:05:50-03:00"
        }
      ]
    },
    {
      "id_operacao": "PETRX430-venda-2026-11-30",
      "status": "dados_insuficientes",
      "fluxo_montagem": 90.00,
      "fluxo_saida_estimado": null,
      "resultado_bruto_estimado": null,
      "pontas": [
        {
          "codigo": "PETRX430",
          "lado_saida": "compra",
          "quantidade": 100,
          "preco_saida_unitario": null,
          "fonte_preco_saida": null,
          "preco_saida_em": null
        }
      ]
    }
  ]
}
```

### Campos

**Raiz**

| Campo | Tipo | Regra |
|---|---|---|
| `periodo.inicio` / `periodo.fim` | datetime com fuso | `fim >= inicio` |
| `moeda` | string | 3 letras (ISO 4217), normalizada para maiúsculas |
| `operacoes` | lista | ≥ 1 item; `id_operacao` único no envio |
| `comentario_analise` | string \| null | opcional, até 20.000 caracteres, texto livre. Vai no e-mail abaixo da tabela: linha em branco separa parágrafos, linhas iniciadas por `- `, `* ` ou `1. ` viram lista, linha curta terminada em `:` vira título. Entra na comparação de idempotência |

**Operação**

| Campo | Tipo | Regra |
|---|---|---|
| `id_operacao` | string | 1–200 caracteres |
| `status` | `"estimativa"` \| `"dados_insuficientes"` | ver abaixo |
| `fluxo_montagem` | decimal | **positivo = dinheiro recebido; negativo = pago** |
| `fluxo_saida_estimado` | decimal \| null | valor líquido de zerar a posição (mesma convenção de sinal) |
| `resultado_bruto_estimado` | decimal \| null | `fluxo_montagem + fluxo_saida_estimado` (tolerância 0,005) |
| `pontas` | lista | ≥ 1; numa trava/spread, **todas** as séries; o fluxo de saída é o valor líquido do desmonte |

**Ponta**

| Campo | Tipo | Regra |
|---|---|---|
| `codigo` | string | alfanumérico; normalizado para maiúsculas |
| `lado_saida` | `"compra"` \| `"venda"` | lado da ordem para desmontar |
| `quantidade` | decimal | > 0 |
| `preco_saida_unitario` | decimal \| null | ≥ 0 |
| `fonte_preco_saida` | string \| null | 1–50 caracteres (ex.: `ultimo_negocio`) |
| `preco_saida_em` | datetime com fuso \| null | horário da cotação usada |

**Regras por status**

- `estimativa`: `fluxo_saida_estimado` e `resultado_bruto_estimado` obrigatórios, e **toda ponta** precisa de `preco_saida_unitario`, `fonte_preco_saida` e `preco_saida_em`.
- `dados_insuficientes` (faltou cotação): `fluxo_saida_estimado` e `resultado_bruto_estimado` **devem ser `null`**; os campos de preço das pontas podem ser `null`.

### Respostas

| Status | Significado | Corpo |
|---|---|---|
| `201 Created` | análise nova gravada | `{"id_analise": "<uuid>", "criado_em": "..."}` |
| `200 OK` | reenvio idempotente (mesma chave **e** mesmo conteúdo): nada é duplicado, volta o mesmo `id_analise`; e-mail não é reenviado | idem |
| `401` | token ausente/inválido | `{"detail": "token inválido ou ausente"}` |
| `409 Conflict` | `Idempotency-Key` já usada com conteúdo diferente | `{"detail": "Idempotency-Key já utilizada com conteúdo diferente"}` |
| `422` | cabeçalho ou corpo inválido (lista de erros em `detail`) | ver abaixo |

Exemplo `201`:

```json
{ "id_analise": "6f0c1f4e-3b6a-4e0e-9a39-0d7f5f7d2a11", "criado_em": "2026-12-02T17:10:03.412-03:00" }
```

Exemplo `422`:

```json
{
  "detail": [
    {
      "type": "value_error",
      "loc": ["body", "operacoes", 0],
      "msg": "Value error, resultado_bruto_estimado (25) deve ser fluxo_montagem + fluxo_saida_estimado (20.00)"
    }
  ]
}
```

### Idempotência — como o cliente deve agir

- Gere a chave **por execução** do agendador e reuse-a em qualquer retentativa da mesma execução (timeout, 5xx, falha de rede).
- Mesmo conteúdo = mesmo resultado, independente de formatação: `180.00` ≡ `180.0`, e o mesmo instante em fusos diferentes é equivalente. A ordem das chaves do JSON não importa.
- Se o conteúdo mudou, **use uma nova chave**; reutilizar a antiga retorna `409`.
- Tratar `200` e `201` como sucesso; **não** retentar em `409`/`422`/`401` sem corrigir a causa.

### Exemplo curl

```bash
curl -i -X POST "$BASE_URL/v1/monitoramento-opcoes/analises" \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: opcoes-2026-12-02T17:10:00-03:00" \
  -d @analise.json
```

---

## Limites e observações

- Máximos: 200 códigos por consulta; janela de 31 dias em `/cotacoes`.
- Timeout de banco: 30 s por consulta.
- Horários são armazenados em UTC e devolvidos em `America/Sao_Paulo`.
- Ambiente de homologação: sem backup automático do banco; não use dados que não possam ser recriados.
- Dúvidas de contrato: consulte `/docs` (sempre reflete a versão em execução).
