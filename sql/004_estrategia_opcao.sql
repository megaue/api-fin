-- 004: estratégias de opções (aba "Estratégias"). Idempotente. Requer a 003.
-- estrategia_opcao        = cabeçalho (Iron Condor CXSE3, Trava de baixa VALE3...)
-- estrategia_opcao_perna  = pontas; "Pendente" da planilha = NULL em qtd_executada/preco_executado
-- vw_estrategia_opcao     = crédito, risco máximo, ganho máximo e pontos de equilíbrio (calculados)
-- Quando a perna for executada, ligue-a à operação real em operacao_opcao_id.
BEGIN;

CREATE TABLE IF NOT EXISTS cotacoes.estrategia_opcao (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    nome                  text NOT NULL,              -- ex.: Iron Condor
    ativo_objeto          text NOT NULL,              -- ex.: CXSE3
    corretora             text,
    conta                 text,                       -- ex.: Clear SwingTrade • conta real
    situacao              text NOT NULL DEFAULT 'Em aberto',
    data_entrada          date NOT NULL,
    vencimento            date NOT NULL,
    status_ordem          text,                       -- ex.: Finalizada
    efetivo_corretora     numeric,                    -- "Efetivo Clear (R$)"
    preco_medio           numeric,                    -- "PM (R$)"
    resultado_aberto      numeric,                    -- marcação informada (R$)
    credito_alvo_unitario numeric,                    -- cenário "Alvo (execução integral)"
    pop                   numeric CHECK (pop BETWEEN 0 AND 1),
    observacoes           text,
    criado_em             timestamptz NOT NULL DEFAULT now(),
    atualizado_em         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT estrategia_opcao_uk UNIQUE (nome, ativo_objeto, data_entrada),
    CHECK (vencimento >= data_entrada)
);

CREATE TABLE IF NOT EXISTS cotacoes.estrategia_opcao_perna (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    estrategia_id       bigint NOT NULL REFERENCES cotacoes.estrategia_opcao(id) ON DELETE CASCADE,
    lado                text NOT NULL CHECK (lado IN ('Compra','Venda')),
    tipo                text NOT NULL CHECK (tipo IN ('PUT','CALL')),
    serie               text NOT NULL,
    strike              numeric NOT NULL,
    qtd_planejada       numeric NOT NULL CHECK (qtd_planejada > 0),
    premio_indicativo   numeric NOT NULL,
    qtd_executada       numeric,
    preco_executado     numeric,
    operacao_opcao_id   bigint REFERENCES cotacoes.operacao_opcao(id) ON DELETE SET NULL,
    CONSTRAINT estrategia_opcao_perna_uk UNIQUE (estrategia_id, lado, tipo, serie)
);
CREATE INDEX IF NOT EXISTS estrategia_opcao_perna_serie_idx ON cotacoes.estrategia_opcao_perna (serie);

CREATE OR REPLACE VIEW cotacoes.vw_estrategia_opcao AS
WITH p AS (
    SELECT estrategia_id,
           min(qtd_planejada)                                              AS qtd_por_ponta,
           sum(CASE lado WHEN 'Venda' THEN 1 ELSE -1 END * qtd_planejada * premio_indicativo) AS credito_total,
           count(*)                                                        AS pernas,
           count(qtd_executada)                                            AS pernas_executadas
    FROM cotacoes.estrategia_opcao_perna GROUP BY estrategia_id
), l AS (  -- maior largura entre strikes por tipo (PUT / CALL)
    SELECT estrategia_id, max(largura) AS largura
    FROM (SELECT estrategia_id, tipo, max(strike) - min(strike) AS largura
          FROM cotacoes.estrategia_opcao_perna GROUP BY estrategia_id, tipo) t
    GROUP BY estrategia_id
), be AS (
    SELECT estrategia_id,
           max(strike) FILTER (WHERE lado='Venda' AND tipo='PUT')  AS strike_put_vendida,
           min(strike) FILTER (WHERE lado='Venda' AND tipo='CALL') AS strike_call_vendida
    FROM cotacoes.estrategia_opcao_perna GROUP BY estrategia_id
)
SELECT e.id, e.nome, e.ativo_objeto, e.corretora, e.conta, e.situacao, e.data_entrada, e.vencimento,
       e.status_ordem, e.efetivo_corretora, e.preco_medio, e.resultado_aberto, e.pop,
       p.qtd_por_ponta, p.pernas, p.pernas_executadas,
       round(p.credito_total / p.qtd_por_ponta, 4)                      AS credito_unitario,
       round(p.credito_total, 2)                                        AS credito_total,
       round(p.credito_total, 2)                                        AS ganho_maximo,
       round(l.largura * p.qtd_por_ponta - p.credito_total, 2)          AS risco_maximo,
       round(be.strike_put_vendida  - p.credito_total / p.qtd_por_ponta, 2) AS equilibrio_inferior,
       round(be.strike_call_vendida + p.credito_total / p.qtd_por_ponta, 2) AS equilibrio_superior,
       e.credito_alvo_unitario,
       round(e.credito_alvo_unitario * p.qtd_por_ponta, 2)              AS credito_total_alvo,
       round(l.largura * p.qtd_por_ponta - e.credito_alvo_unitario * p.qtd_por_ponta, 2) AS risco_maximo_alvo,
       round(be.strike_put_vendida  - e.credito_alvo_unitario, 2)       AS equilibrio_inferior_alvo,
       round(be.strike_call_vendida + e.credito_alvo_unitario, 2)       AS equilibrio_superior_alvo
FROM cotacoes.estrategia_opcao e
JOIN p  ON p.estrategia_id  = e.id
JOIN l  ON l.estrategia_id  = e.id
JOIN be ON be.estrategia_id = e.id;

INSERT INTO cotacoes.estrategia_opcao
 (nome, ativo_objeto, corretora, conta, data_entrada, vencimento, status_ordem,
  efetivo_corretora, preco_medio, resultado_aberto, credito_alvo_unitario, pop, observacoes)
VALUES
 ('Iron Condor','CXSE3','Clear','SwingTrade • conta real','2026-12-01','2026-12-18','Finalizada',
  0.20,0.20,-1.00,NULL,NULL,
  'A lista resumida da Clear mostra Qtd 200 e Qtd Executada "–". Conferir no detalhamento as quantidades e os preços executados por ponta. Crédito e risco correspondem à montagem de 100 por ponta; a quantidade 200 do resumo não foi usada para duplicar a posição.'),
 ('Trava de baixa com CALL','VALE3','Clear',NULL,'2026-12-01','2027-01-15',NULL,
  NULL,NULL,NULL,0.60,0.5877,
  'Execução informada pelo usuário em 01/12/2026. Preços e quantidades executadas por ponta pendentes. Fonte: boleta do Profit/Clear; cenários antes de taxas.')
ON CONFLICT ON CONSTRAINT estrategia_opcao_uk DO NOTHING;

INSERT INTO cotacoes.estrategia_opcao_perna
 (estrategia_id, lado, tipo, serie, strike, qtd_planejada, premio_indicativo)
SELECT e.id, v.lado, v.tipo, v.serie, v.strike, v.qtd, v.premio
FROM (VALUES
 ('Iron Condor','CXSE3','2026-12-01'::date,'Compra','PUT', 'CXSEX214',19.17,100,0.15),
 ('Iron Condor','CXSE3','2026-12-01','Venda', 'PUT', 'CXSEX22', 19.67,100,0.24),
 ('Iron Condor','CXSE3','2026-12-01','Venda', 'CALL','CXSEL23', 20.67,100,0.30),
 ('Iron Condor','CXSE3','2026-12-01','Compra','CALL','CXSEL234',21.17,100,0.19),
 ('Trava de baixa com CALL','VALE3','2026-12-01','Venda', 'CALL','VALEA601',58.39,100,2.11),
 ('Trava de baixa com CALL','VALE3','2026-12-01','Compra','CALL','VALEA598',59.89,100,1.52)
) AS v(nome, ativo, entrada, lado, tipo, serie, strike, qtd, premio)
JOIN cotacoes.estrategia_opcao e
  ON e.nome = v.nome AND e.ativo_objeto = v.ativo AND e.data_entrada = v.entrada
ON CONFLICT ON CONSTRAINT estrategia_opcao_perna_uk DO NOTHING;

COMMIT;
