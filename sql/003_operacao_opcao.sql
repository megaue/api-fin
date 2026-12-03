-- 003: operações com opções (venda e compra), controle fiscal. Idempotente.
-- A tabela guarda SÓ os dados informados; resultado/conferência são calculados na view.
-- lado 'Venda'  : desfecho Recompra | Vencimento | Exercício   (fórmulas da planilha)
-- lado 'Compra' : desfecho Venda    | Vencimento | Exercício
-- preco_encerramento_unitario = preço da recompra (lado Venda) ou da venda (lado Compra).
BEGIN;

CREATE TABLE IF NOT EXISTS cotacoes.operacao_opcao (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    lado               text    NOT NULL DEFAULT 'Venda' CHECK (lado IN ('Venda','Compra')),
    data_abertura      date    NOT NULL,
    data_desfecho      date,
    serie              text    NOT NULL,
    tipo               text    NOT NULL CHECK (tipo IN ('PUT','CALL')),
    regime             text    NOT NULL CHECK (regime IN ('Comum','Day trade')),
    desfecho           text    CHECK (desfecho IN ('Recompra','Venda','Vencimento','Exercício')),
    quantidade         numeric NOT NULL CHECK (quantidade > 0),
    premio_unitario    numeric NOT NULL,
    preco_encerramento_unitario numeric,
    strike             numeric,
    taxas_totais       numeric,
    custo_fiscal_acoes numeric,
    criado_em          timestamptz NOT NULL DEFAULT now(),
    atualizado_em      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT operacao_opcao_lote_uk UNIQUE (lado, data_abertura, serie, tipo, regime, quantidade),
    CONSTRAINT operacao_opcao_desfecho_ck CHECK ((desfecho IS NULL) = (data_desfecho IS NULL)),
    CONSTRAINT operacao_opcao_lado_desfecho_ck CHECK (
        desfecho IS NULL OR desfecho = 'Vencimento' OR desfecho = 'Exercício'
        OR (lado = 'Venda' AND desfecho = 'Recompra')
        OR (lado = 'Compra' AND desfecho = 'Venda'))
);
CREATE INDEX IF NOT EXISTS operacao_opcao_serie_idx ON cotacoes.operacao_opcao (serie);

CREATE OR REPLACE VIEW cotacoes.vw_operacao_opcao AS
WITH c AS (
    SELECT o.*,
        CASE
            WHEN o.desfecho IS NULL THEN 'Em aberto'
            WHEN o.data_desfecho >= o.data_abertura
             AND (o.desfecho = 'Vencimento'
               OR (o.desfecho IN ('Recompra','Venda') AND o.preco_encerramento_unitario IS NOT NULL)
               OR (o.desfecho = 'Exercício' AND o.strike IS NOT NULL
                   AND (o.tipo = CASE o.lado WHEN 'Venda' THEN 'PUT' ELSE 'CALL' END
                        OR o.custo_fiscal_acoes IS NOT NULL)))
            THEN 'OK' ELSE 'Revisar dados'
        END AS conferencia
    FROM cotacoes.operacao_opcao o
)
SELECT c.id, c.lado, c.data_abertura, c.data_desfecho, c.serie, c.tipo, c.regime, c.desfecho,
       c.quantidade, c.premio_unitario, c.preco_encerramento_unitario, c.strike,
       c.taxas_totais, c.custo_fiscal_acoes,
       CASE
         WHEN c.conferencia <> 'OK' THEN NULL
         WHEN c.lado = 'Venda' THEN
              CASE c.desfecho
                WHEN 'Exercício' THEN
                     CASE WHEN c.tipo = 'CALL'
                          THEN round(c.quantidade*(c.strike+c.premio_unitario)
                                     - coalesce(c.taxas_totais,0) - c.custo_fiscal_acoes, 2) END
                ELSE round(c.quantidade*(c.premio_unitario
                           - CASE WHEN c.desfecho='Recompra' THEN c.preco_encerramento_unitario ELSE 0 END)
                           - coalesce(c.taxas_totais,0), 2)
              END
         ELSE
              CASE c.desfecho
                WHEN 'Exercício' THEN
                     CASE WHEN c.tipo = 'PUT'
                          THEN round(c.quantidade*(c.strike-c.premio_unitario)
                                     - coalesce(c.taxas_totais,0) - c.custo_fiscal_acoes, 2) END
                WHEN 'Vencimento' THEN round(-c.quantidade*c.premio_unitario - coalesce(c.taxas_totais,0), 2)
                ELSE round(c.quantidade*(c.preco_encerramento_unitario - c.premio_unitario)
                           - coalesce(c.taxas_totais,0), 2)
              END
       END AS resultado_tributavel,
       -- custo de aquisição das ações recebidas no exercício (Venda PUT / Compra CALL)
       CASE WHEN c.conferencia = 'OK' AND c.desfecho = 'Exercício' THEN
            CASE WHEN c.lado = 'Venda' AND c.tipo = 'PUT'
                 THEN round(c.quantidade*(c.strike-c.premio_unitario) + coalesce(c.taxas_totais,0), 2)
                 WHEN c.lado = 'Compra' AND c.tipo = 'CALL'
                 THEN round(c.quantidade*(c.strike+c.premio_unitario) + coalesce(c.taxas_totais,0), 2)
            END
       END AS custo_aquisicao_acoes,
       c.conferencia
FROM c;

INSERT INTO cotacoes.operacao_opcao
 (lado, data_abertura, data_desfecho, serie, tipo, regime, desfecho, quantidade,
  premio_unitario, preco_encerramento_unitario, strike, taxas_totais)
VALUES
 ('Venda','2026-11-24','2026-11-27','BBDCX160','PUT', 'Comum','Recompra',300,0.23,0.04666666666666667,13.41,0.10),
 ('Venda','2026-11-24','2026-11-27','BPACX491','PUT', 'Comum','Recompra',100,0.95,0.21,48.55,0.14),
 ('Venda','2026-11-24','2026-11-27','LWSAX326','PUT', 'Comum','Recompra',300,0.18,0.05,3.26,0.09),
 ('Venda','2026-11-30',NULL,'SAUDL170','CALL','Comum',NULL,500,0.22,NULL,17.09,NULL),
 ('Venda','2026-11-30',NULL,'AXIAL54', 'CALL','Comum',NULL,100,0.55,NULL,54.00,NULL),
 ('Venda','2026-11-30',NULL,'PETRX429','PUT', 'Comum',NULL,200,0.90,NULL,41.16,NULL),
 ('Venda','2026-11-30',NULL,'ITSAL150','CALL','Comum',NULL,700,0.12,NULL,14.99,NULL),
 ('Venda','2026-11-30',NULL,'BBASL211','CALL','Comum',NULL,600,0.12,NULL,19.70,NULL),
 ('Venda','2026-11-30',NULL,'CMIGL122','CALL','Comum',NULL,600,0.10,NULL,12.05,NULL)
ON CONFLICT ON CONSTRAINT operacao_opcao_lote_uk DO NOTHING;

COMMIT;
