-- 018: pagamentos de DARF do imposto de renda, ligados ao mês de apuração. Idempotente.
-- valor_calculado guarda o que o painel calculava no momento do registro: se uma nota ou correção mudar o mês depois, a
-- diferença aparece na tela. O comprovante tem dados pessoais: fica só aqui e só sai pela rota protegida do painel.
BEGIN;

CREATE TABLE IF NOT EXISTS cotacoes.darf_pagamento (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    competencia     date    NOT NULL CHECK (extract(day FROM competencia) = 1),  -- primeiro dia do mês de apuração
    codigo          integer NOT NULL DEFAULT 6015,
    data_pagamento  date    NOT NULL,
    principal       numeric NOT NULL CHECK (principal > 0),   -- só ele abate o imposto calculado
    multa           numeric NOT NULL DEFAULT 0 CHECK (multa >= 0),
    juros           numeric NOT NULL DEFAULT 0 CHECK (juros >= 0),
    valor_calculado numeric NOT NULL,
    comprovante     bytea,                                    -- PDF, opcional
    criado_em       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT darf_pagamento_uk UNIQUE (competencia, codigo, data_pagamento, principal, multa, juros)
);

COMMIT;
