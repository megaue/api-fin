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
      "book": { "coletado_em": "2026-12-02T17:09:48.128-03:00", "oferta_compra": 41.85, "oferta_venda": 41.86,
                "volume_oferta_compra": 12500, "volume_oferta_venda": 8300 },
      "delta": null, "gama": null, "theta": null, "vega": null, "rho": null,
      "vi_bid": null, "vi_ask": null, "vi_vh": null,
      "strike": null, "vencimento": null, "dias_uteis_vencimento": null, "dias_corridos_vencimento": null,
      "lote_padrao": null, "contratos_abertos": null,
      "valor_intrinseco": null, "valor_extrinseco": null, "black_scholes": null
    },
    {
      "codigo": "CMIGL122",
      "pregao": "2026-12-04",
      "intervalo_em": "2026-12-04T13:00:00-03:00",
      "arquivo_salvo_em": "2026-12-04T12:59:41.701-03:00",
      "ultimo_negocio_em": "2026-12-04T11:31:39-03:00",
      "ultimo": 0.02,
      "negocios": 4,
      "book": { "coletado_em": "2026-12-04T12:59:41.701-03:00", "oferta_compra": 0.02, "oferta_venda": 0.03,
                "volume_oferta_compra": 100000, "volume_oferta_venda": 83900 },
      "delta": 0.18387708052656482, "gama": 0.3404781340819214, "theta": -0.011461882404797584,
      "vega": 0.5948826006981037, "rho": 0.07893130501513257,
      "vi_bid": 0.23395538330078125, "vi_ask": 0.260009765625, "vi_vh": 0.6701159791549732,
      "strike": 12.05, "vencimento": "2026-12-18", "dias_uteis_vencimento": 11, "dias_corridos_vencimento": 15,
      "lote_padrao": 100, "contratos_abertos": 508700,
      "valor_intrinseco": 0.0, "valor_extrinseco": 0.02, "black_scholes": 0.07587072793198257
    }
  ],
  "sem_cotacao": ["XXXX1"],
  "ultima_coleta_geral_em": "2026-12-02T17:10:12.396-03:00",
  "liquidez": [
    { "codigo": "PETR4", "ultimo_negocio_em": "2026-12-02T17:09:46-03:00",
      "ultima_coleta_em": "2026-12-02T17:10:12.396-03:00", "situacao": "negociando" }
  ]
}
```

- `cotacoes`: um item por intervalo disponível de cada código, em ordem cronológica.
- `sem_cotacao`: códigos pedidos sem nenhuma cotação no período (não é erro).
- `liquidez`: um resumo por código **cadastrado** pedido, **independente da janela** (considera todo o histórico):
  - `ultimo_negocio_em`: último negócio conhecido, mesmo anterior à janela (`null` se nunca houve).
  - `ultima_coleta_em`: última coleta que trouxe o código.
  - `situacao`, regra da API (referência = `ultima_coleta_geral_em`, a última ingestão de qualquer ativo):
    - `coleta_parada`: a coleta do código está atrasada em relação à ingestão geral por mais de 15 min (`COLETA_ATRASO_MAX_MINUTOS`) → problema de coleta.
    - `sem_negocio_recente`: coleta em dia, mas o último negócio tem mais de 30 min (`LIQUIDEZ_LIMITE_MINUTOS`) → opção sem negócios.
    - `negociando`: coleta em dia e negócio dentro do limite.
  - Códigos inexistentes aparecem só em `sem_cotacao`.

#### Campos de cada item de `cotacoes`

**Horários — qual é qual**

| Campo | Significado |
|---|---|
| `ultimo_negocio_em` | horário do último **negócio** (preço `ultimo`). Não é o horário do book. |
| `arquivo_salvo_em` | horário da **coleta** desta linha. |
| `book.coletado_em` | horário da **coleta do book** (mesmo valor de `arquivo_salvo_em`; repetido para ficar explícito). |
| `intervalo_em` | início/fim do intervalo de 10 min em que a linha foi agrupada. |

**`book`** (objeto sempre presente; campos `null` quando a coleta não trouxe o book — ex.: coleta sem book)

| Campo | Tipo | Unidade |
|---|---|---|
| `oferta_compra` (bid) / `oferta_venda` (ask) | número | R$ por unidade |
| `volume_oferta_compra` / `volume_oferta_venda` | inteiro | **unidades** do ativo (opção: múltiplo de `lote_padrao`, não número de lotes) |

**Gregas e volatilidade** (só opções; `null` para ações)

| Campo | Unidade |
|---|---|
| `delta`, `gama` | adimensionais (gama = variação do delta por R$ 1 no objeto) |
| `theta` | R$ por opção **por dia** (negativo = perde valor) |
| `vega` | R$ por opção para +1 ponto de volatilidade |
| `rho` | R$ por opção para +1 ponto de juros |
| `vi_bid`, `vi_ask` | volatilidade implícita **em fração anual** (`0.26` = 26%) |
| `vi_vh` | relação entre a vol. implícita e a histórica, em fração |

**Dados da série** (só opções; `null` para ações)

| Campo | Unidade |
|---|---|
| `strike` | R$ (do cadastro do ativo) |
| `vencimento` | data `AAAA-MM-DD` (do cadastro do ativo) |
| `dias_uteis_vencimento`, `dias_corridos_vencimento` | dias, contados na coleta |
| `lote_padrao` | unidades por lote |
| `contratos_abertos` | posições em aberto, em unidades |
| `valor_intrinseco`, `valor_extrinseco`, `black_scholes` | R$ por unidade |

Regra de ausentes: campo sem valor na coleta é `null`; **`0` é valor real** e é preservado (ex.: `valor_intrinseco: 0.0` em opção fora do dinheiro).

> As unidades de `theta`, `vega`, `rho`, `vi_*` e `vi_vh` foram inferidas dos valores gravados (ex.: `vi_ask` 0.26 ↔ 26% a.a.); confirmar com o responsável pela coleta antes de depender delas em cálculo financeiro.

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
| `201 Created` | análise nova gravada | `{"id_analise": "<uuid>", "criado_em": "...", "duplicada": false}` |
| `200 OK` | reenvio idempotente (mesma chave **e** mesmo conteúdo): nada é duplicado, volta o mesmo `id_analise`; e-mail não é reenviado | idem, `"duplicada": false` |
| `200 OK` + `"duplicada": true` | **análise duplicada**: os dados (operações, quantidades, preços de saída e horários dos preços) são iguais aos da **última** análise gravada, mesmo com `Idempotency-Key` nova. Nada é gravado nem enviado por e-mail | `{"id_analise": "<da anterior>", "criado_em": "<da anterior>", "duplicada": true}` |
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

### Duplicidade por conteúdo ("novo" é definido pela API)

- A API compara o hash dos **dados** com o da última análise gravada. Entram no hash: `id_operacao`, `status`, `fluxo_montagem`, e por ponta `codigo`, `lado_saida`, `quantidade`, `preco_saida_unitario`, `preco_saida_em`. **Não** entram: `periodo`, `moeda`, `comentario_analise`, `fonte_preco_saida`, resultados derivados e a `Idempotency-Key`.
- Igual → **HTTP 200** com `"duplicada": true` (e não 409; `409` continua só para chave reutilizada com conteúdo diferente). O cliente deve tratar como `motivo=hash_igual`.
- Qualquer preço ou horário de preço diferente muda o hash e a análise é gravada normalmente (`201`).
- Replay da mesma `Idempotency-Key` continua `200` com `"duplicada": false`.

### Exemplo curl

```bash
curl -i -X POST "$BASE_URL/v1/monitoramento-opcoes/analises" \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: opcoes-2026-12-02T17:10:00-03:00" \
  -d @analise.json
```

---

## 4. Operações e estratégias de opções (`/v1/opcoes`)

Todos os endpoints exigem `Authorization: Bearer <token>`. Os valores calculados
(`resultado_tributavel`, `conferencia`, crédito, risco, equilíbrios) vêm das views
`vw_operacao_opcao` e `vw_estrategia_opcao`; nunca são enviados nem gravados.

| Método | Caminho | Resposta |
|---|---|---|
| `POST` | `/v1/opcoes/operacoes` | `201` linha da view; `409` lote já cadastrado; `422` validação |
| `GET` | `/v1/opcoes/operacoes` | `{total, limit, offset, itens[]}` |
| `POST` | `/v1/opcoes/estrategias` | `201` estratégia + `perna_detalhe[]`; `409` duplicada; `422` validação / `operacao_opcao_id` inexistente |
| `GET` | `/v1/opcoes/estrategias` | `{total, limit, offset, itens[]}` (cada item com `perna_detalhe[]`) |

**POST operacoes** — obrigatórios: `data_abertura`, `serie`, `tipo` (`PUT`/`CALL`), `quantidade` (>0),
`premio_unitario`. Opcionais: `lado` (`Venda` padrão / `Compra`), `regime` (`Comum` padrão / `Day trade`),
`desfecho` (`Recompra`, `Venda`, `Vencimento`, `Exercício`) e `data_desfecho` (sempre juntos),
`preco_encerramento_unitario`, `strike`, `taxas_totais`, `custo_fiscal_acoes`.
`Recompra` só para `Venda`; `Venda` só para `Compra`. Unicidade: `lado + data_abertura + serie + tipo + regime + quantidade`.

**GET operacoes** — filtros: `serie`, `lado`, `tipo`, `desfecho`, `em_aberto`, `conferencia`
(`OK`/`Em aberto`/`Revisar dados`), `abertura_de`, `abertura_ate`, `limit` (1–1000, padrão 100), `offset`.

**POST estrategias** — `nome`, `ativo_objeto`, `data_entrada`, `vencimento` e `pernas[]` (mín. 1) obrigatórios;
perna: `lado`, `tipo`, `serie`, `strike`, `qtd_planejada` (+ `premio_indicativo`, `qtd_executada`,
`preco_executado`, `operacao_opcao_id`). Opcionais: `corretora`, `conta`, `situacao`, `status_ordem`,
`efetivo_corretora`, `preco_medio`, `resultado_aberto`, `credito_alvo_unitario`, `pop` (0–1), `observacoes`.
Estratégia e pernas são gravadas na mesma transação.

**GET estrategias** — filtros: `situacao`, `ativo_objeto`, `nome` (contém), `vencimento_de`, `vencimento_ate`,
`limit` (1–500), `offset`.

### Exemplos curl

```bash
BASE=https://api-fin-homolog.megaue.com.br
# cadastrar operação
curl -X POST $BASE/v1/opcoes/operacoes -H "Authorization: Bearer $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"data_abertura":"2026-12-01","serie":"VALEA601","tipo":"CALL","quantidade":100,"premio_unitario":2.11}'
# listar operações em aberto
curl "$BASE/v1/opcoes/operacoes?em_aberto=true&limit=50" -H "Authorization: Bearer $API_TOKEN"
# cadastrar estratégia
curl -X POST $BASE/v1/opcoes/estrategias -H "Authorization: Bearer $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"nome":"Trava de baixa VALE3","ativo_objeto":"VALE3","data_entrada":"2026-12-01","vencimento":"2027-01-15",
       "pernas":[{"lado":"Venda","tipo":"CALL","serie":"VALEA601","strike":58.39,"qtd_planejada":100,"premio_indicativo":2.11},
                 {"lado":"Compra","tipo":"CALL","serie":"VALEA598","strike":59.89,"qtd_planejada":100,"premio_indicativo":1.52}]}'
# listar estratégias em aberto
curl "$BASE/v1/opcoes/estrategias?situacao=Em%20aberto" -H "Authorization: Bearer $API_TOKEN"
```

---

### 4.1 `POST /v1/opcoes/operacoes/{id}/encerramento`

Registra um encerramento **já executado na corretora**. Localiza o lote por `id` em `cotacoes.operacao_opcao`.
Exige `Authorization: Bearer` e o header `Idempotency-Key`. **Requer `sql/006_encerramento_opcao.sql`** (colunas `sequencia`,
`lote_origem_id`, nova chave única e tabela de idempotência).

| Campo | Regra |
|---|---|
| `desfecho` | `Recompra` (lote `Venda`), `Venda` (lote `Compra`), `Vencimento`, `Exercício` |
| `data_desfecho` | obrigatória, >= `data_abertura` |
| `quantidade` | opcional; ausente ou igual ao saldo = total; menor = parcial; maior = 422 |
| `preco_encerramento_unitario` | obrigatório em Recompra/Venda; proibido em Vencimento/Exercício |
| `taxas_totais` | **total**: custos do lote (abertura + encerramento); `0` se confirmado sem taxa |
| `taxas_encerramento` / `taxas_abertura` | forma alternativa (obrigatória no **parcial**): encerramento somado à abertura (a informada ou a já gravada; se não houver nenhuma, 422) |
| `strike` | obrigatório no Exercício (strike efetivo) |
| `custo_fiscal_acoes` | obrigatório quando o exercício vende ações (CALL vendida, PUT comprada) |

Informe exatamente um entre `taxas_totais` e `taxas_encerramento`.

**Total:** atualiza o próprio lote, preservando `data_abertura`, `serie`, `lado`, `regime`, `quantidade`, `premio_unitario`.

**Parcial (uma transação):** reduz `quantidade` do lote aberto e cria um lote encerrado (`lote_origem_id` = original, `sequencia`
própria, mesmos dados de entrada). Taxas de abertura rateadas por quantidade (a soma é exata); as de encerramento ficam na parte encerrada.

**Idempotência:** mesma chave + mesmo conteúdo = `200` com `repetida: true` (nada regravado); mesma chave com conteúdo
diferente = `409`. Lote já encerrado = `409`; inexistente = `404`.

**Estratégia:** o resultado vai no lote vinculado (`estrategia_opcao_perna.operacao_opcao_id`). `situacao` só vira `Encerrada`
quando **todas** as pernas têm lote vinculado já encerrado; `qtd_executada`/`preco_executado` das pernas não mudam.

**Resposta:** linha de `vw_operacao_opcao` do lote encerrado (no parcial, o novo lote) com `resultado_tributavel`,
`conferencia`, `custo_aquisicao_acoes`, mais `saldo_aberto` (linha do lote remanescente ou `null`), `estrategias` e `repetida`.
Exemplo: 700 ITSAL150 vendidas a 0,12 e recompradas a 0,03 com `taxas_totais: 0` → `resultado_tributavel = 63.00`.

## Limites e observações

- Máximos: 200 códigos por consulta; janela de 31 dias em `/cotacoes`.
- Timeout de banco: 30 s por consulta.
- Horários são armazenados em UTC e devolvidos em `America/Sao_Paulo`.
- Ambiente de homologação: sem backup automático do banco; não use dados que não possam ser recriados.
- Dúvidas de contrato: consulte `/docs` (sempre reflete a versão em execução).
