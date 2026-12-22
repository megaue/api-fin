-- 015: a nota importada também guarda os lançamentos de ações que saíram dela. Idempotente. Requer a 014.
BEGIN;

ALTER TABLE cotacoes.nota_corretagem ADD COLUMN IF NOT EXISTS acao_ids bigint[] NOT NULL DEFAULT '{}';

COMMIT;
