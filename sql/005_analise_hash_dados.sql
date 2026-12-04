-- Hash apenas dos dados de mercado/resultado (exclui periodo, comentario, fonte, Idempotency-Key).
-- Usado para detectar análise duplicada em relação à ÚLTIMA gravada.
ALTER TABLE cotacoes.analise ADD COLUMN IF NOT EXISTS hash_dados text;
CREATE INDEX IF NOT EXISTS analise_criado_em_idx ON cotacoes.analise (criado_em DESC);
