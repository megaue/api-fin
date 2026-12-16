-- 010: estratégias compostas passam a viver em operacao_opcao (uma linha por perna/lote).
-- estrategia_opcao   = só cabeçalho (metadados). A situação deixa de ser coluna: é derivada das linhas.
-- operacao_opcao.estrategia_id nunca é removido (histórico do grupo, mesmo após desmonte parcial).
-- Situação derivada: 'Em aberto' (todas as pernas abertas), 'Desmontada parcialmente' (alguma encerrada e
-- alguma aberta; as abertas passam a ser tratadas como simples), 'Encerrada' (nenhuma aberta).
-- vw_estrategia_opcao_perna = uma linha por perna original (lote_origem_id IS NULL), com a quantidade ORIGINAL.
-- Idempotente.
BEGIN;

ALTER TABLE cotacoes.operacao_opcao
    ADD COLUMN IF NOT EXISTS estrategia_id bigint REFERENCES cotacoes.estrategia_opcao(id) ON DELETE RESTRICT;
CREATE INDEX IF NOT EXISTS operacao_opcao_estrategia_idx ON cotacoes.operacao_opcao (estrategia_id)
    WHERE estrategia_id IS NOT NULL;

-- migra as pernas (só se a tabela antiga ainda existir)
DO $$
BEGIN
  IF to_regclass('cotacoes.estrategia_opcao_perna') IS NOT NULL THEN
    -- pernas já ligadas a um lote: apenas marca o lote (e as partes dele)
    UPDATE cotacoes.operacao_opcao o SET estrategia_id = p.estrategia_id
      FROM cotacoes.estrategia_opcao_perna p
     WHERE p.operacao_opcao_id IS NOT NULL
       AND (o.id = p.operacao_opcao_id OR o.lote_origem_id = p.operacao_opcao_id);
    -- pernas sem lote: cria a linha (execução se houver, senão o planejado)
    INSERT INTO cotacoes.operacao_opcao
        (lado, data_abertura, serie, tipo, regime, quantidade, premio_unitario, strike, ativo_objeto,
         ativo_objeto_origem, estrategia_id)
    SELECT p.lado, e.data_entrada, p.serie, p.tipo, 'Comum', coalesce(p.qtd_executada, p.qtd_planejada),
           coalesce(p.preco_executado, p.premio_indicativo), p.strike, e.ativo_objeto, 'confirmado', e.id
      FROM cotacoes.estrategia_opcao_perna p JOIN cotacoes.estrategia_opcao e ON e.id = p.estrategia_id
     WHERE p.operacao_opcao_id IS NULL
    ON CONFLICT ON CONSTRAINT operacao_opcao_lote_uk DO UPDATE SET estrategia_id = EXCLUDED.estrategia_id;
  END IF;
END $$;

DROP VIEW IF EXISTS cotacoes.vw_estrategia_opcao;
DROP TABLE IF EXISTS cotacoes.estrategia_opcao_perna;
ALTER TABLE cotacoes.estrategia_opcao DROP COLUMN IF EXISTS situacao;

CREATE OR REPLACE VIEW cotacoes.vw_estrategia_opcao_perna AS
SELECT o.id AS operacao_opcao_id, o.estrategia_id, o.lado, o.tipo, o.serie, o.strike,
       o.quantidade + coalesce(f.qtd, 0) AS qtd_planejada,
       o.premio_unitario                 AS premio_indicativo,
       o.quantidade + coalesce(f.qtd, 0) AS qtd_executada,
       o.premio_unitario                 AS preco_executado,
       o.id
FROM cotacoes.operacao_opcao o
LEFT JOIN LATERAL (SELECT sum(c.quantidade) AS qtd FROM cotacoes.operacao_opcao c
                   WHERE c.lote_origem_id = o.id) f ON true
WHERE o.estrategia_id IS NOT NULL AND o.lote_origem_id IS NULL;

CREATE OR REPLACE VIEW cotacoes.vw_estrategia_opcao AS
WITH p AS (
    SELECT estrategia_id,
           min(qtd_planejada)                                              AS qtd_por_ponta,
           sum(CASE lado WHEN 'Venda' THEN 1 ELSE -1 END * qtd_planejada * premio_indicativo) AS credito_total,
           count(*)                                                        AS pernas
    FROM cotacoes.vw_estrategia_opcao_perna GROUP BY estrategia_id
), l AS (
    SELECT estrategia_id, max(largura) AS largura
    FROM (SELECT estrategia_id, tipo, max(strike) - min(strike) AS largura
          FROM cotacoes.vw_estrategia_opcao_perna GROUP BY estrategia_id, tipo) t
    GROUP BY estrategia_id
), be AS (
    SELECT estrategia_id,
           max(strike) FILTER (WHERE lado='Venda' AND tipo='PUT')  AS strike_put_vendida,
           min(strike) FILTER (WHERE lado='Venda' AND tipo='CALL') AS strike_call_vendida
    FROM cotacoes.vw_estrategia_opcao_perna GROUP BY estrategia_id
), s AS (
    SELECT estrategia_id,
           count(*) FILTER (WHERE desfecho IS NULL)     AS n_abertas,
           count(*) FILTER (WHERE desfecho IS NOT NULL) AS n_encerradas
    FROM cotacoes.operacao_opcao WHERE estrategia_id IS NOT NULL GROUP BY estrategia_id
)
SELECT e.id, e.nome, e.ativo_objeto, e.corretora, e.conta,
       CASE WHEN s.n_abertas = 0 THEN 'Encerrada'
            WHEN s.n_encerradas > 0 THEN 'Desmontada parcialmente'
            ELSE 'Em aberto' END                                        AS situacao,
       e.data_entrada, e.vencimento,
       e.status_ordem, e.efetivo_corretora, e.preco_medio, e.resultado_aberto, e.pop,
       p.qtd_por_ponta, p.pernas, p.pernas                              AS pernas_executadas,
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
JOIN be ON be.estrategia_id = e.id
JOIN s  ON s.estrategia_id  = e.id;

COMMIT;
