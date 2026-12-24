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

## Notas de negociação (PDF)

Menu "Notas" (`/painel/notas`), com Importar e Histórico (notas já importadas e o que cada uma gravou). Requer `sql/014`, `sql/015` e `sql/016`. Lê os leiautes da Clear para
bolsa e futuros (várias notas por arquivo, com ou sem senha), cruza com o que já está lançado e grava só o que for
confirmado na tela:

- opções: abertura, fechamento ou day trade;
- ações à vista, inclusive fracionário e day trade;
- day trade de futuros (mini-índice etc.), na tabela `futuro_operacao`, que entra no IR;
- LFTS11 e LFTB11 em Renda fixa: compra = aporte com taxas, venda = resgate sem taxas. Ganho e IR retido são informados
  na tela, porque a nota não traz.

FIIs são ignorados. Termo, exercício e futuro que não seja day trade aparecem na prévia, mas são lançados à mão. As taxas
da nota são rateadas entre as operações; o IRRF não entra nas taxas: é
rateado entre as operações (day trade pelo lucro, comum pelo valor vendido) e abate a DARF na aba Imposto de renda. O IRRF
comum só conta se foi descontado do líquido da nota.

## Preços de fechamento e cadastro de opções

**Preços (Mais Retorno).** `python -m app.mais_retorno` (ou `POST /painel/api/precos/atualizar`, com o `PAINEL_TOKEN`) grava
o fechamento em `cotacao_fechamento`. Só consulta opções sem preço na coleta intradiária; ações, opções já coletadas e
séries só de operações encerradas ficam de fora. Começa pelas que não têm preço nenhum; as que só têm o fechamento gravado
aqui seguem sendo atualizadas. Em cada grupo, primeiro o que está em carteira.

**Strike e vencimento (B3).** Antes dos preços, a rotina diária baixa arquivos de cotações históricas (COTAHIST) e completa o
que falta em `ativo`, sem limite de idade da operação: para série aberta, procura nos últimos 5 pregões; para operação
encerrada, ou aberta que não apareceu neles, usa o pregão da própria operação. O que ela não achar fica no botão "Sem
strike/vencimento" do painel, com o pregão do arquivo a baixar no site da B3 e enviar ali. Nos dois casos, só preenche o que
está vazio e só aceita pregão a até 30 dias da operação, porque a B3 reutiliza os códigos. O arquivo do dia traz apenas as
séries negociadas nele. A B3 ajusta o strike quando o ativo-objeto paga proventos; um strike já preenchido não acompanha.
Atenção: a página de cotações históricas da B3 veda coleta automatizada; o download foi mantido por decisão do dono do
projeto. Falha na B3 não impede a busca de preços.

A API executa a rotina sozinha todo dia às 12:00 de São Paulo (`MAIS_RETORNO_HORARIO`), qualquer que seja o fuso do
servidor. Se estiver fora do ar nesse horário, executa ao voltar, no mesmo dia. `rotina_execucao` garante uma execução por
dia, mesmo com vários workers, e guarda o resultado.

Requer `sql/017` (aplicar **antes** de publicar: o painel lê a tabela nova) e `MAIS_RETORNO_TOKEN`. Cada código custa 1
crédito do plano, com limite de `MAIS_RETORNO_LIMITE` (16, que cabe nos 500 créditos mensais do plano grátis) por execução; `--simular` mostra a fila sem gastar nada. O
fechamento sai com um pregão de atraso e sem book. O painel usa a coleta intradiária e só recorre ao fechamento quando ele
é de um pregão mais novo ou é o único preço. `POST /cotacoes` não muda.

## Painel web

`GET /painel` serve a tela (abas: operações abertas com resultado, IR estimado do mês com compensação de prejuízo,
histórico das operações por mês). Os dados vêm de `/painel/api/{abertas,ir,historico}`, protegidos por Bearer com
`PAINEL_TOKEN` (distinto de `API_TOKEN`; vazio = painel desativado). O IR é estimativa: swing 15%, day trade 20%,
lucro com ações comuns isento até R$ 20 mil em vendas no mês, prejuízo compensa só na mesma categoria, DARF 6015 com o
IRRF das notas importadas abatido e mínimo de R$ 10.

**Pagamento da DARF.** Na aba Imposto de renda, "Registrar pagamento" liga a DARF paga ao mês de apuração. O comprovante em
PDF (até 700 KB) é opcional: se for o do Santander, preenche os campos. O valor calculado no momento do registro fica
guardado; se uma nota ou correção mudar o mês depois, a tela mostra quanto falta ou quanto foi pago a mais. Diferença menor
que R$ 10 soma ao mês seguinte; pagamento a mais não é abatido. Requer `sql/018`; sem ela, o IR abre normalmente, mas o
registro falha. O comprovante tem dados pessoais e fica só no banco, na tabela `darf_pagamento`.
