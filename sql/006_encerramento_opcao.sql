-- 006: encerramento de lotes de opções (total e parcial). Requer 003 e 004. Idempotente.
-- 1) sequencia + lote_origem_id: a chave única do lote incluía `quantidade`; num encerramento parcial o
--    saldo aberto e a parte encerrada (ou parciais do mesmo tamanho) podem ter a mesma quantidade.
--    `sequencia` = 0 no lote original; 1, 2, ... nas partes encerradas do mesmo lote (atribuída pela API).
-- 2) operacao_opcao_encerramento: registra cada solicitação (Idempotency-Key) para que repetir a mesma
--    solicitação não grave a execução duas vezes.
-- 3) vw_operacao_opcao passa a expor lote_origem_id (coluna nova no FIM; o resto da view não muda).
BEGIN;

ALTER TABLE cotacoes.operacao_opcao ADD COLUMN IF NOT EXISTS sequencia int NOT NULL DEFAULT 0 CHECK (sequencia >= 0);
ALTER TABLE cotacoes.operacao_opcao ADD COLUMN IF NOT EXISTS lote_origem_id bigint REFERENCES cotacoes.operacao_opcao(id);

ALTER TABLE cotacoes.operacao_opcao DROP CONSTRAINT IF EXISTS operacao_opcao_lote_uk;
ALTER TABLE cotacoes.operacao_opcao ADD CONSTRAINT operacao_opcao_lote_uk
    UNIQUE (lado, data_abertura, serie, tipo, regime, quantidade, sequencia);
CREATE INDEX IF NOT EXISTS operacao_opcao_origem_idx ON cotacoes.operacao_opcao (lote_origem_id);

CREATE TABLE IF NOT EXISTS cotacoes.operacao_opcao_encerramento (
    idempotency_key       text PRIMARY KEY,
    hash_conteudo         text NOT NULL,
    operacao_origem_id    bigint NOT NULL REFERENCES cotacoes.operacao_opcao(id),
    operacao_encerrada_id bigint NOT NULL REFERENCES cotacoes.operacao_opcao(id),
    parcial               boolean NOT NULL,
    criado_em             timestamptz NOT NULL DEFAULT now()
);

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
       CASE WHEN c.conferencia = 'OK' AND c.desfecho = 'Exercício' THEN
            CASE WHEN c.lado = 'Venda' AND c.tipo = 'PUT'
                 THEN round(c.quantidade*(c.strike-c.premio_unitario) + coalesce(c.taxas_totais,0), 2)
                 WHEN c.lado = 'Compra' AND c.tipo = 'CALL'
                 THEN round(c.quantidade*(c.strike+c.premio_unitario) + coalesce(c.taxas_totais,0), 2)
            END
       END AS custo_aquisicao_acoes,
       c.conferencia,
       c.lote_origem_id
FROM c;

COMMIT;
