-- 017: preço de fechamento diário vindo de API externa (Mais Retorno). Idempotente.
-- Fica separado de cotacoes.cotacao, que é da coleta intradiária (com book): misturar as duas falsearia o horário da
-- última coleta usado em POST /cotacoes. Guarda o código, e não ativo_id, porque série lançada pode não ter cadastro.
BEGIN;

CREATE TABLE IF NOT EXISTS cotacoes.cotacao_fechamento (
    codigo     text    NOT NULL,
    pregao     date    NOT NULL,
    fechamento numeric NOT NULL CHECK (fechamento > 0),   -- sem ajuste por proventos
    fonte      text    NOT NULL,
    gravado_em timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (codigo, pregao)
);

-- última consulta por código: evita gastar crédito de novo no mesmo dia, ou com código que a fonte não tem
CREATE TABLE IF NOT EXISTS cotacoes.cotacao_consulta (
    codigo       text PRIMARY KEY,
    consultado_em timestamptz NOT NULL DEFAULT now(),
    situacao     text NOT NULL CHECK (situacao IN ('ok','sem_negocio','nao_encontrado'))
);

-- uma linha por dia: garante que só um worker execute a rotina e guarda o resultado para consulta
CREATE TABLE IF NOT EXISTS cotacoes.rotina_execucao (
    rotina       text NOT NULL,
    dia          date NOT NULL,
    iniciado_em  timestamptz NOT NULL DEFAULT now(),
    terminado_em timestamptz,
    resultado    jsonb,
    PRIMARY KEY (rotina, dia)
);

COMMIT;
