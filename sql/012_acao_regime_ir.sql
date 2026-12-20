-- 012: regime (Comum / Day trade) e origem por exercício nas ações, para a apuração conjunta de IR com as opções.
-- IN RFB 1585/2015: art. 64 (perdas de operações comuns à vista/opções/futuro/termo compensam entre si) e
-- art. 65 §§ 10-11 (day trade só com day trade). Idempotente. Lançamentos antigos ficam como 'Comum' / sem exercício.
BEGIN;

ALTER TABLE cotacoes.acao_lancamento
    ADD COLUMN IF NOT EXISTS regime text NOT NULL DEFAULT 'Comum',
    ADD COLUMN IF NOT EXISTS exercicio_opcao boolean NOT NULL DEFAULT false;

DO $$ BEGIN
    ALTER TABLE cotacoes.acao_lancamento ADD CONSTRAINT acao_lancamento_regime_ck
        CHECK (regime IN ('Comum', 'Day trade'));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    -- day trade não tem saldo inicial nem vem de exercício
    ALTER TABLE cotacoes.acao_lancamento ADD CONSTRAINT acao_lancamento_regime_tipo_ck
        CHECK (regime = 'Comum' OR (tipo IN ('compra', 'venda') AND NOT exercicio_opcao));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

COMMENT ON COLUMN cotacoes.acao_lancamento.regime IS
    'Day trade: compra e venda do mesmo ativo no mesmo dia; não altera o preço médio da posição.';
COMMENT ON COLUMN cotacoes.acao_lancamento.exercicio_opcao IS
    'Lançamento gerado por exercício de opção. Na venda, o resultado já entra no IR da opção (custo_fiscal_acoes); '
    'aqui só conta para o limite de R$ 20 mil de vendas no mês.';

COMMIT;
