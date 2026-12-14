-- 009: motor de margem estimada (B3, método proxy_hp2). Idempotente. NÃO aplicada: exige autorização.
-- Importações são imutáveis e idempotentes por (fonte, data_base, versao_leiaute, sha256_conteudo).
-- Nenhuma tabela aqui movimenta garantias nem envia ordens: só guarda referências e resultados.
BEGIN;

CREATE TABLE IF NOT EXISTS cotacoes.margem_importacao (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fonte           text   NOT NULL CHECK (fonte IN ('MT','LIMITES')),
    data_base       date   NOT NULL,
    versao_leiaute  text   NOT NULL,
    sha256_conteudo text   NOT NULL,
    sha256_arquivo  text,
    n_instrumentos  integer,
    n_registros     integer,
    criado_em       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT margem_importacao_uk UNIQUE (fonte, data_base, versao_leiaute, sha256_conteudo)
);
CREATE INDEX IF NOT EXISTS margem_importacao_fonte_data_idx ON cotacoes.margem_importacao (fonte, data_base DESC);

-- MaximumTheoreticalMargin, holdingDay 2. NULL em compra/venda/credito = campo vazio (nulo ≠ zero).
CREATE TABLE IF NOT EXISTS cotacoes.margem_instrumento (
    importacao_id bigint  NOT NULL REFERENCES cotacoes.margem_importacao(id) ON DELETE CASCADE,
    codigo        text    NOT NULL,
    id_mt         text    NOT NULL,
    origem        text    NOT NULL,
    preco         numeric NOT NULL,
    compra        numeric,
    venda         numeric,
    cred_phi1     numeric,
    cred_phi2     numeric,
    PRIMARY KEY (importacao_id, codigo)
);

CREATE TABLE IF NOT EXISTS cotacoes.margem_limite (
    importacao_id bigint  NOT NULL REFERENCES cotacoes.margem_importacao(id) ON DELETE CASCADE,
    codigo        text    NOT NULL,
    isin          text,
    limite        numeric NOT NULL CHECK (limite >= 0),
    PRIMARY KEY (importacao_id, codigo)
);

-- equivalência app -> B3 com validade (ex.: LFTS11 -> LFTSETF11). Sem correspondência ativa = rejeitar.
CREATE TABLE IF NOT EXISTS cotacoes.margem_equivalencia (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    app         text NOT NULL,
    b3          text NOT NULL,
    isin        text,
    id_mt       text,
    valido_de   date NOT NULL,
    valido_ate  date,
    fonte       text,
    CONSTRAINT margem_equivalencia_uk UNIQUE (app, valido_de),
    CHECK (valido_ate IS NULL OR valido_ate >= valido_de)
);

-- garantias declaradas pela conta (confirmadas pelo usuário; não prova depósito na B3)
CREATE TABLE IF NOT EXISTS cotacoes.margem_garantia (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conta      text    NOT NULL DEFAULT 'principal',
    ativo      text    NOT NULL,
    quantidade numeric NOT NULL CHECK (quantidade > 0),
    valido_de  date    NOT NULL,
    criado_em  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT margem_garantia_uk UNIQUE (conta, ativo, valido_de)
);

-- resultados: 'conta' (posição real) separado de 'simulacao'
CREATE TABLE IF NOT EXISTS cotacoes.margem_resultado (
    id               uuid PRIMARY KEY,
    conta            text NOT NULL DEFAULT 'principal',
    tipo             text NOT NULL CHECK (tipo IN ('conta','simulacao')),
    data_posicao     date NOT NULL,
    data_base_mt     date NOT NULL,
    metodo           text NOT NULL,
    versao_calculo   text NOT NULL,
    entradas         jsonb NOT NULL,
    hashes_fontes    jsonb NOT NULL,
    resultado        jsonb NOT NULL,
    criado_em        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS margem_resultado_conta_idx ON cotacoes.margem_resultado (conta, tipo, data_posicao DESC, criado_em DESC);

COMMIT;
