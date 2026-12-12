-- 008: snapshot mensal da rentabilidade da carteira (um ponto por mês, atualizado até o mês virar). Idempotente.
BEGIN;
CREATE TABLE IF NOT EXISTS cotacoes.rentabilidade_mensal (
    mes             text PRIMARY KEY CHECK (mes ~ '^\d{4}-(0[1-9]|1[0-2])$'),
    patrimonio      numeric NOT NULL,
    capital         numeric NOT NULL,
    realizado       numeric NOT NULL,
    nao_realizado   numeric NOT NULL,
    resultado_total numeric NOT NULL,
    retorno_pct     numeric,
    atualizado_em   timestamptz NOT NULL DEFAULT now()
);
COMMIT;
