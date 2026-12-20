-- 013: tipo da estratégia (montagem manual no painel) e ganho/risco/equilíbrio corretos para travas a débito.
-- estrategia_opcao.tipo: NULL nas estratégias antigas (continuam com as fórmulas de antes, sem mudança).
-- Travas a débito: ganho máximo = largura × qtd − débito; risco máximo = débito;
--   alta (CALL) -> equilibrio_superior = strike da CALL comprada + débito/qtd;
--   baixa (PUT) -> equilibrio_inferior = strike da PUT comprada − débito/qtd.
-- Crédito (travas a crédito, iron condor, personalizada e antigas): ganho máximo = crédito, como antes.
-- A view mantém as colunas antigas na mesma ordem e acrescenta tipo_estrategia no fim. Idempotente. Requer a 010.
BEGIN;

ALTER TABLE cotacoes.estrategia_opcao ADD COLUMN IF NOT EXISTS tipo text;
ALTER TABLE cotacoes.estrategia_opcao DROP CONSTRAINT IF EXISTS estrategia_opcao_tipo_ck;
ALTER TABLE cotacoes.estrategia_opcao ADD CONSTRAINT estrategia_opcao_tipo_ck CHECK (tipo IN (
    'trava_alta_credito', 'trava_alta_debito', 'trava_baixa_credito', 'trava_baixa_debito',
    'iron_condor', 'personalizada'));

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
           max(strike) FILTER (WHERE lado='Venda'  AND tipo='PUT')  AS strike_put_vendida,
           min(strike) FILTER (WHERE lado='Venda'  AND tipo='CALL') AS strike_call_vendida,
           max(strike) FILTER (WHERE lado='Compra' AND tipo='PUT')  AS strike_put_comprada,
           min(strike) FILTER (WHERE lado='Compra' AND tipo='CALL') AS strike_call_comprada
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
       CASE WHEN e.tipo IN ('trava_alta_debito','trava_baixa_debito')
            THEN round(l.largura * p.qtd_por_ponta + p.credito_total, 2)
            ELSE round(p.credito_total, 2) END                          AS ganho_maximo,
       CASE WHEN e.tipo IN ('trava_alta_debito','trava_baixa_debito')
            THEN round(-p.credito_total, 2)
            ELSE round(l.largura * p.qtd_por_ponta - p.credito_total, 2) END AS risco_maximo,
       CASE e.tipo
            WHEN 'trava_baixa_debito' THEN round(be.strike_put_comprada + p.credito_total / p.qtd_por_ponta, 2)
            WHEN 'trava_alta_debito'  THEN NULL
            ELSE round(be.strike_put_vendida - p.credito_total / p.qtd_por_ponta, 2) END AS equilibrio_inferior,
       CASE e.tipo
            WHEN 'trava_alta_debito'  THEN round(be.strike_call_comprada - p.credito_total / p.qtd_por_ponta, 2)
            WHEN 'trava_baixa_debito' THEN NULL
            ELSE round(be.strike_call_vendida + p.credito_total / p.qtd_por_ponta, 2) END AS equilibrio_superior,
       e.credito_alvo_unitario,
       round(e.credito_alvo_unitario * p.qtd_por_ponta, 2)              AS credito_total_alvo,
       round(l.largura * p.qtd_por_ponta - e.credito_alvo_unitario * p.qtd_por_ponta, 2) AS risco_maximo_alvo,
       round(be.strike_put_vendida  - e.credito_alvo_unitario, 2)       AS equilibrio_inferior_alvo,
       round(be.strike_call_vendida + e.credito_alvo_unitario, 2)       AS equilibrio_superior_alvo,
       e.tipo                                                           AS tipo_estrategia
FROM cotacoes.estrategia_opcao e
JOIN p  ON p.estrategia_id  = e.id
JOIN l  ON l.estrategia_id  = e.id
JOIN be ON be.estrategia_id = e.id
JOIN s  ON s.estrategia_id  = e.id;

COMMIT;
