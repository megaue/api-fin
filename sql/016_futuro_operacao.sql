-- 016: day trade de contratos futuros (mini-índice, minidólar...), para a apuração de IR. Idempotente. Requer a 014.
-- Uma linha por contrato e dia, já encerrada. O resultado em reais vem da nota (soma dos ajustes dos negócios);
-- resultado para o IR = resultado_bruto - taxas, na categoria day trade (IN RFB 1585/2015, art. 65).
BEGIN;

CREATE TABLE IF NOT EXISTS cotacoes.futuro_operacao (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    data            date    NOT NULL,
    contrato        text    NOT NULL,                     -- ex.: WINZ26
    vencimento      date,
    regime          text    NOT NULL DEFAULT 'Day trade' CHECK (regime = 'Day trade'),
    quantidade      numeric NOT NULL CHECK (quantidade > 0),  -- contratos comprados = vendidos
    preco_compra    numeric NOT NULL,                     -- preço médio, em pontos
    preco_venda     numeric NOT NULL,
    resultado_bruto numeric NOT NULL,                     -- em reais, antes das taxas
    taxas           numeric NOT NULL DEFAULT 0 CHECK (taxas >= 0),
    observacao      text,
    cancelado_em    timestamptz,
    motivo_cancelamento text,
    criado_em       timestamptz NOT NULL DEFAULT now(),
    CHECK ((cancelado_em IS NULL) = (motivo_cancelamento IS NULL))
);
CREATE INDEX IF NOT EXISTS futuro_operacao_data_idx ON cotacoes.futuro_operacao (data);

-- a nota de futuros não traz data de liquidação
ALTER TABLE cotacoes.nota_corretagem ALTER COLUMN data_liquidacao DROP NOT NULL;

COMMIT;
