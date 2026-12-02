CREATE TABLE IF NOT EXISTS cotacoes.analise (
    id_analise       uuid PRIMARY KEY,
    idempotency_key  text NOT NULL UNIQUE,
    hash_conteudo    text NOT NULL,
    periodo_inicio   timestamptz NOT NULL,
    periodo_fim      timestamptz NOT NULL,
    moeda            char(3) NOT NULL,
    criado_em        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cotacoes.analise_operacao (
    id_analise                uuid NOT NULL REFERENCES cotacoes.analise(id_analise) ON DELETE CASCADE,
    id_operacao               text NOT NULL,
    status                    text NOT NULL CHECK (status IN ('estimativa', 'dados_insuficientes')),
    fluxo_montagem            numeric NOT NULL,
    fluxo_saida_estimado      numeric,
    resultado_bruto_estimado  numeric,
    PRIMARY KEY (id_analise, id_operacao),
    CHECK (status = 'estimativa' OR (fluxo_saida_estimado IS NULL AND resultado_bruto_estimado IS NULL))
);

CREATE TABLE IF NOT EXISTS cotacoes.analise_ponta (
    id_analise            uuid NOT NULL,
    id_operacao           text NOT NULL,
    ordem                 int  NOT NULL,
    codigo                text NOT NULL,
    lado_saida            text NOT NULL CHECK (lado_saida IN ('compra', 'venda')),
    quantidade            numeric NOT NULL CHECK (quantidade > 0),
    preco_saida_unitario  numeric,
    fonte_preco_saida     text,
    preco_saida_em        timestamptz,
    PRIMARY KEY (id_analise, id_operacao, ordem),
    FOREIGN KEY (id_analise, id_operacao)
        REFERENCES cotacoes.analise_operacao(id_analise, id_operacao) ON DELETE CASCADE
);
