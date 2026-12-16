-- 011: resultado realizado por estratégia = soma de vw_operacao_opcao.resultado_tributavel das linhas com estrategia_id.
-- 'parcial' = ainda há perna em aberto (ou perna encerrada sem resultado calculável: conferência 'Revisar dados').
-- Só lê dados; idempotente. Requer 006 e 010.
BEGIN;

CREATE OR REPLACE VIEW cotacoes.vw_estrategia_resultado AS
SELECT e.id AS estrategia_id, e.nome, e.ativo_objeto,
       coalesce(sum(v.resultado_tributavel) FILTER (WHERE o.desfecho IS NOT NULL), 0)::numeric(14,2) AS resultado_realizado,
       count(*) FILTER (WHERE o.desfecho IS NULL)                                   AS pernas_abertas,
       count(*) FILTER (WHERE o.desfecho IS NOT NULL AND v.resultado_tributavel IS NOT NULL) AS pernas_encerradas,
       count(*) FILTER (WHERE o.desfecho IS NOT NULL AND v.resultado_tributavel IS NULL)     AS pernas_revisar,
       (count(*) FILTER (WHERE o.desfecho IS NULL
                           OR (o.desfecho IS NOT NULL AND v.resultado_tributavel IS NULL)) > 0) AS parcial,
       max(o.data_desfecho)                                                          AS data_ultimo_desfecho
FROM cotacoes.estrategia_opcao e
JOIN cotacoes.operacao_opcao o ON o.estrategia_id = e.id
JOIN cotacoes.vw_operacao_opcao v ON v.id = o.id
GROUP BY e.id, e.nome, e.ativo_objeto;

COMMIT;
