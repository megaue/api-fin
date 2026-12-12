-- 007: posições (ações, renda fixa, proventos) e vínculo da opção ao ativo-objeto. Idempotente.
-- Lançamentos nunca são apagados: erro = cancelamento (cancelado_em/motivo), mantendo o histórico.
-- idempotency_key (opcional) + hash_conteudo evitam duplicar o mesmo lançamento em reenvio.
BEGIN;

CREATE TABLE IF NOT EXISTS cotacoes.acao_lancamento (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    data            date    NOT NULL,
    ativo           text    NOT NULL,                     -- código em cotacoes.ativo (sem strike/vencimento)
    tipo            text    NOT NULL CHECK (tipo IN ('saldo_inicial','compra','venda')),
    quantidade      numeric NOT NULL CHECK (quantidade > 0),
    preco           numeric NOT NULL CHECK (preco >= 0),
    taxas           numeric NOT NULL DEFAULT 0 CHECK (taxas >= 0),
    observacao      text,
    idempotency_key text UNIQUE,
    hash_conteudo   text,
    cancelado_em    timestamptz,
    motivo_cancelamento text,
    criado_em       timestamptz NOT NULL DEFAULT now(),
    CHECK ((cancelado_em IS NULL) = (motivo_cancelamento IS NULL))
);
CREATE INDEX IF NOT EXISTS acao_lancamento_ativo_idx ON cotacoes.acao_lancamento (ativo, data);

CREATE TABLE IF NOT EXISTS cotacoes.provento (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    data            date    NOT NULL,
    ativo           text    NOT NULL,
    tipo            text    NOT NULL CHECK (tipo IN ('dividendo','jcp','aluguel')),
    valor_bruto     numeric NOT NULL CHECK (valor_bruto > 0),
    ir              numeric NOT NULL DEFAULT 0 CHECK (ir >= 0),
    observacao      text,
    idempotency_key text UNIQUE,
    hash_conteudo   text,
    cancelado_em    timestamptz,
    motivo_cancelamento text,
    criado_em       timestamptz NOT NULL DEFAULT now(),
    CHECK ((cancelado_em IS NULL) = (motivo_cancelamento IS NULL))
);

CREATE TABLE IF NOT EXISTS cotacoes.rf_titulo (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    nome       text NOT NULL UNIQUE,
    emissor    text,
    tipo       text,                -- CDB, LCI, Tesouro...
    indexador  text,                -- CDI, IPCA, Prefixado...
    taxa       text,                -- ex.: 110% CDI
    vencimento date,
    liquidez   text,
    ativo      boolean NOT NULL DEFAULT true,
    criado_em  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cotacoes.rf_lancamento (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    titulo_id       bigint NOT NULL REFERENCES cotacoes.rf_titulo(id),
    data            date   NOT NULL,
    tipo            text   NOT NULL CHECK (tipo IN ('aporte','ganho','resgate')),
    valor_bruto     numeric NOT NULL CHECK (valor_bruto > 0),
    ir_iof          numeric NOT NULL DEFAULT 0 CHECK (ir_iof >= 0),
    observacao      text,
    idempotency_key text UNIQUE,
    hash_conteudo   text,
    cancelado_em    timestamptz,
    motivo_cancelamento text,
    criado_em       timestamptz NOT NULL DEFAULT now(),
    CHECK ((cancelado_em IS NULL) = (motivo_cancelamento IS NULL))
);
CREATE INDEX IF NOT EXISTS rf_lancamento_titulo_idx ON cotacoes.rf_lancamento (titulo_id, data);

-- vínculo da opção ao ativo-objeto (PETR3 x PETR4): explícito; padrão por raiz quando não informado
CREATE TABLE IF NOT EXISTS cotacoes.raiz_ativo (
    raiz         text PRIMARY KEY,        -- 4 primeiras letras da série (PETR, VALE...)
    ativo_objeto text NOT NULL
);
INSERT INTO cotacoes.raiz_ativo (raiz, ativo_objeto)
VALUES ('PETR','PETR4'), ('VALE','VALE3'), ('ITUB','ITUB4')
ON CONFLICT (raiz) DO NOTHING;

ALTER TABLE cotacoes.operacao_opcao ADD COLUMN IF NOT EXISTS ativo_objeto text;
ALTER TABLE cotacoes.operacao_opcao ADD COLUMN IF NOT EXISTS ativo_objeto_origem text
    CHECK (ativo_objeto_origem IN ('informado','padrao','confirmado'));

COMMIT;
