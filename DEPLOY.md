# Deploy — api-fin

Imagem Docker (`Dockerfile`), porta **8000**, health check em `GET /health`. Pipeline em `Jenkinsfile`.

## Variáveis de ambiente (injetar como SEGREDOS; nunca no Git/imagem/log)

| Variável | Obrigatória | Descrição |
|---|---|---|
| `DATABASE_URL` | sim | `postgresql://USUARIO:SENHA@HOST:PORTA/cotacao`. Dentro do cluster o host é `10.10.0.3`; fora, exige IP liberado na porta 15341 no hPanel. |
| `API_TOKEN` | sim | Token Bearer do `POST /v1/monitoramento-opcoes/analises`. Gerar um novo por ambiente (`python -c "import secrets;print(secrets.token_urlsafe(32))"`). O agendador usa o mesmo valor. |
| `PAINEL_TOKEN` | não | Token da tela `/painel` (operações abertas, IR do mês, histórico). Distinto do `API_TOKEN`. Vazio = painel desativado (503). Gerar um por ambiente, mesmo comando acima. |
| `MAIS_RETORNO_TOKEN` | não | Token da API da Mais Retorno (segredo). Vazio = atualização de fechamentos desligada. |
| `MAIS_RETORNO_LIMITE` | não (16) | Códigos consultados por execução; cada um custa 1 crédito do plano. |
| `MAIS_RETORNO_HORARIO` | não (12:00) | Horário da rotina diária, em São Paulo. |
| `POOL_MAX_SIZE` | não (5) | Conexões por worker no pool de leitura. O banco aceita no máximo 20 no total; a escrita usa mais 2 por worker. Com 2 workers o uso é ~14. |
| `MAX_CODIGOS` | não (200) | Máx. de códigos por consulta. |
| `MAX_JANELA_DIAS` | não (31) | Janela máxima de consulta. |
| `LOCAWEB_API_TOKEN` | não | Token da API de envio Locaweb (segredo; mesmo do `email-service`). Vazio = não envia e-mail (só aviso no log). |
| `LOCAWEB_API_FROM_EMAIL` | não | Remetente, precisa estar no domínio autenticado (padrão `no-reply@envios.megaue.com.br`). |
| `LOCAWEB_API_FROM_NAME` | não | Nome do remetente. |
| `EMAIL_DESTINO` | não | Destinatário do aviso (padrão: `lucviery@gmail.com`). Envio via `POST https://api.smtplw.com.br/v1/messages`. |

Os valores de homolog são repassados pelo responsável **por canal seguro** (cofre/gerenciador de segredos), não por este repositório.
No Jenkins: criar credenciais do tipo *Secret text* (`cotacao-database-url`, `cotacao-api-token`) e injetá-las no deploy.

## Banco
- Aplicar `sql/001_analise.sql` antes do primeiro start de cada ambiente (`psql -f`). Cria `analise`, `analise_operacao`, `analise_ponta` no schema `cotacoes`.
- Homolog **não tem backup automático**; produção precisa ter (as análises gravadas não são reproduzíveis).
- Recomendado em produção: usuário de aplicação com apenas SELECT em `ativo`/`cotacao` e INSERT/SELECT nas tabelas `analise*`, em vez do dono do banco.

## Pendências para produção
- TLS (proxy reverso) na frente da API.
- `POST /cotacoes` ainda não exige autenticação.
- Testes de integração (`RUN_INTEGRATION=1 pytest`) gravam no banco apontado por `DATABASE_URL` — usar só contra homolog/teste.

### MT da B3

A imagem ativa B3_MT_ATIVO=true. Fora do Docker o padrão é desligado.
Requer sql/009_margem.sql e sql/017_cotacao_fechamento.sql já aplicados.
Das 04h às 08h (inclusive) de São Paulo, a API consulta a data do MT em Pesquisa por Pregão
a cada 15 minutos até a primeira importação bem-sucedida. Só baixa o ZIP se a data indicada
for mais recente que a última base importada ou se não houver base.
Sem novidade, continua consultando até as 08h. Erros de leitura da página geram nova
tentativa dentro da janela, sem usar a data do relógio no nome do arquivo. Acompanhe os logs de rotina_mt e cotacoes.rotina_execucao
(rotina b3_mt). Falhas preservam a última base. Não há gravação do ZIP em disco.

GET /painel/api/margem/importacoes/mt usa o Bearer do painel e retorna
data_base e criado_em da base mais recente (ambos null sem importação).
O POST do painel preserva o histórico, inclusive ao enviar um MT antigo.
