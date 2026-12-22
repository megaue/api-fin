-- 014: notas de negociação importadas pelo painel (PDF). Idempotente. Requer a 006.
-- Impede importar a mesma nota duas vezes e guarda quais operações saíram dela. O PDF, a senha e os dados pessoais
-- da nota não são gravados. operacao_ids: lotes abertos pela nota e lotes (ou partes) encerrados por ela.
BEGIN;

CREATE TABLE IF NOT EXISTS cotacoes.nota_corretagem (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    corretora_cnpj  text    NOT NULL,
    corretora       text,
    numero          text    NOT NULL,
    data_pregao     date    NOT NULL,
    data_liquidacao date    NOT NULL,
    valor_liquido   numeric NOT NULL,               -- positivo = a receber
    taxas           numeric NOT NULL,               -- sem o IRRF; rateadas entre as operações
    irrf_day_trade  numeric NOT NULL DEFAULT 0,
    irrf_operacoes  numeric NOT NULL DEFAULT 0,
    operacao_ids    bigint[] NOT NULL,
    itens           jsonb   NOT NULL,
    criado_em       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT nota_corretagem_uk UNIQUE (corretora_cnpj, numero, data_pregao)
);

COMMIT;
