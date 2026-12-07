# Bot "Torre" no Slack — mapa do que ele avisa

Bot: app Slack **Torre de Marketplaces** (`infra/slack/torre-bot`), sempre no
privado de quem está em `EXPEDICAO_ALERTA_DESTINATARIOS` (e-mails do Slack,
separados por vírgula, no Render).

Tudo roda na API (`apps/api`), chamado por crons do app
`torre-alerta-gatilho` no GoDeploy. O cron só repassa; a regra mora na API.
Nenhuma mensagem se repete: cada uma leva em `metadata` a chave de cada item,
e o envio pula quem já recebeu aquela chave (ver `app/services/slack_dm.py`).

## Visão geral

| # | O quê | Quando chega | Rota | Cron (GoDeploy, UTC) |
|---|---|---|---|---|
| A1 | Vencidos da Shopee acima de 3% da fila | na hora; lembra às 9h, 13h e 17h; avisa quando volta | `POST /api/v1/alertas/expedicao-vencidos` | `*/15 * * * *` |
| A2 | LDR acima do teto (qualquer marca × canal) | na hora, no máximo 1 vez por dia por conta | `POST /api/v1/alertas/criticos` | `*/15 * * * *` |
| A3 | Performance oficial crítica (todas as marcas; Mercado Livre e Shopee) | na hora, 1 vez por fotografia diária | `POST /api/v1/alertas/criticos` | `*/15 * * * *` |
| A4 | TikTok: pedidos vencidos acima de 3% dos em aberto (mesmo número da tela) | na hora; de novo às 9h, 13h e 17h enquanto continuar acima | `POST /api/v1/alertas/criticos` | `*/15 * * * *` |
| A5 | Vencem hoje: quantos pedidos têm prazo hoje, por canal, etapa e marca | todo dia às 9h | `POST /api/v1/alertas/expedicao-dia?momento=manha` | `0 12 * * *` |
| A6 | Corte da coleta: o que vence hoje e ainda não saiu | todo dia às 15h30 | `POST /api/v1/alertas/expedicao-dia?momento=corte` | `30 18 * * *` |
| R1 | Report diário: GMV de ontem, avanços e problemas | todo dia às 8h (Brasília) | `POST /api/v1/alertas/report-diario` | `0 11 * * *` |
| R2 | Robô de anúncios por estoque: o que desligou/desligaria, alertas e zerados | todo dia, ao fim do DAG `marketplace_estoque_anuncios` (Airflow) | `POST /api/v1/alertas/anuncios-estoque` | — (chamada pelo Airflow) |
| R2 | Robô de anúncios parou com erro (etapa, tentativa, se já podia ter mexido em anúncio) | na hora, no canal `#proj-ttk-liga-desliga` | `POST /api/v1/alertas/anuncios-estoque/erro` | — (chamada pelo Airflow) |
| R2 | Vigia do robô: hoje não chegou relatório nenhum | todo dia às 9h30, no canal `#proj-ttk-liga-desliga` | `POST /api/v1/alertas/anuncios-estoque/vigia` | `30 12 * * *` |

Horário de Brasília = UTC−3 (sem horário de verão).

## A1 — Vencidos da Shopee (já existia)

Regra em `app/services/alerta_vencidos.py`: pedidos vencidos ÷ fila da Shopee,
acima de 3%. Avisa ao entrar, lembra às 9h, 13h e 17h enquanto continuar
acima e avisa uma vez quando volta.

## A2 — LDR acima do teto

A mesma faixa "LDR · últimos 7 dias" do topo da Expedição, com as mesmas fontes
e a mesma meta/teto (confirmados em 04/11/2026):

| Canal | Fonte | Meta | Teto |
|---|---|---|---|
| Shopee | `expedicao_shopee_ldr_service.obter_ldr` (reserva: `shopee_ldr_dm_service`) | 2% | 5% |
| Mercado Livre | `ml_ldr_service.obter_ldr_ml` | 3% | 6% |
| TikTok Shop | `expedicao_tiktok_service.obter_serie` (coleta) | 2% | 4% |

* **Crítico (DM na hora):** taxa **acima do teto** e base de pelo menos 30
  pedidos. Base menor pode dar um percentual alto sem significar nada.
* **Atenção (só no report):** entre a meta e o teto.
* Chave: `ldr:<canal>:<marca>:<dia>`. A DM sai no máximo uma vez por dia por
  conta enquanto ela continuar acima do teto.
* Fonte fora do ar = o canal fica de fora, nunca vira 0%.

## A3 — Performance oficial (todas as marcas, os 3 canais)

A mesma seção "Performance · nota oficial de cada conta" da Expedição
(`performance_oficial_service.montar_performance_oficial`), lida para **todas as
marcas** de cada canal em `CANAIS_SAUDE` (`app/services/torre_alertas.py`).

| Canal | Fonte | Crítico (DM na hora) | Atenção (só no report) |
|---|---|---|---|
| Mercado Livre | reputação do vendedor (API /users), fotografia diária | métrica acima do limite MercadoLíder (reclamações 1%, mediações 0,5%, canceladas 0,5%, envios com atraso 6%); termômetro fora do verde; perda do MercadoLíder | métrica em 80% do limite ou mais |
| Shopee | Saúde da Conta (API ou bot do Seller Centre), fotografia diária | nota da loja "Ruim"; punição em andamento; métrica fora da meta | nota "Precisa melhorar"; pontos de penalidade; métrica com limite máximo em 80% dele ou mais |
| TikTok Shop | ainda sem fonte oficial (Shop Performance Score só tem API para lojas dos EUA) | — | o report avisa "Ainda sem nota oficial: TikTok Shop" |

* Chave: `saude:<canal>:<marca>:<sinal>:<dia da fotografia>`, uma DM por sinal
  por fotografia.
* O botão da DM abre `/performance-contas?canal=<canal>&brands=<marca>`.
* Fonte fora do ar tira só aquele canal, e o report diz qual ficou de fora.
* No report, as contas sem nenhum sinal entram em "Avanços" ("Performance
  oficial em ordem no Mercado Livre: ...").

A LDR de todas as marcas nos 3 canais já entra pela A2.

## A4 — Vencidos no TikTok

O mesmo raciocínio do A1, para o TikTok Shop: que parte do que está em aberto já
passou do prazo? Desde 07/12/2026 a conta sai da fotografia dos pedidos em aberto
(`expedicao_tiktok_abertos_service.obter_abertos`), a mesma do cartão "Vencidos" da
tela `/expedicao/tiktok`. Antes ela vinha da série do LDR, que contava ~880 pedidos
da Black já coletados (sem data de coleta) como parados: 930 no alerta contra 48 na tela.

* **vencidos:** pedidos em aberto que passaram do prazo (envio ou coleta);
* **em aberto:** todos os pedidos ainda não coletados.

* **Crítico (DM):** vencidos acima de **3%** dos em aberto (o mesmo limite do A1),
  com base de pelo menos 30 pedidos. A DM lista as marcas acima do limite.
* Fonte fora do ar: o alerta diz "indisponível", nunca "0 vencidos".
* Chave: `vencidos:tiktokshop:<dia>:<turno>`, com turno `00`, `09`, `13` ou `17`
  (Brasília). Enquanto continuar acima, avisa no máximo 4 vezes por dia.
* O prazo é **reconstruído** pela regra de 2 dias úteis, não é o SLA oficial do
  TikTok. A DM diz isso.
* **Mercado Livre fica de fora** enquanto a trava `expedicao_ml_prazo_enabled`
  estiver desligada. Hoje a fotografia do ML marca como vencido o envio que já
  foi coletado, e o alerta sairia falso.

## A5 e A6 — Vencem hoje e corte da coleta

Regra em `app/services/torre_expedicao_dia.py`. Serve para o time começar o dia
pelo que vence hoje e, no fim da tarde, cobrar a coleta antes do prazo.

* **Shopee e Mercado Livre:** fila do lote servido (`marts.expedicao_fila_atual`),
  com o dia do prazo em Brasília e a etapa publicada. O ML só entra quando a tela
  mostra o prazo dele (`expedicao_service.prazo_publicado`).
* **TikTok Shop:** pendentes de **coleta** com vencimento hoje, da série diária
  (o prazo é reconstruído e não há etapa).
* **A5 (9h):** total que vence hoje por canal, separado em:
  * :red_circle: **ainda não prontos**: a preparar, a faturar, a imprimir, em separação;
  * :truck: **aguardando coleta**.

  Vêm também as marcas e, em nota, os travados, os já vencidos e quantos vencem
  no próximo dia de prazo.
* **A6 (15h30):** o que vence hoje e ainda não saiu: primeiro o que nem está
  pronto, depois o que aguarda coleta, por marca.
* Fotografia com mais de 3 h tira o canal da mensagem, com uma nota dizendo
  qual ficou de fora. Se nada vence hoje, não manda nada.
* Chave: `expedicao-dia:<manha|corte>:<dia>`, uma DM por pessoa por momento.
* O botão abre `/expedicao?channel=<canal>&visao=detalhe` (com `&marca=` quando
  é uma marca só).

## Outras visões da Expedição que valem alerta (ainda não implementadas)

| Visão | Onde está | Por que ajuda | Ideia de alerta |
|---|---|---|---|
| Travados (`is_stalled`) | fila, `stalled_count` | pedido parado sem andar de etapa | nota diária com o total por marca; DM quando subir muito de um dia para o outro |
| Abertos há mais de 48 h (`over_48h`) | fila, `over_48h_count` | atraso que ainda não virou vencido | entrar no A5 como linha própria |
| Zumbis (`is_source_zombie`) | fila, `zombie_count` | pedido que a fonte parou de atualizar | aviso ao time de dados, não à operação |
| Fotografia atrasada | `source_freshness_status`, `effective_at` | a tela mostra número velho | DM quando a fila não atualiza há mais de 2 h em horário comercial |
| Vence amanhã (`due_next_day`) | fila | dá para adiantar hoje | já entra como nota no A5 e no A6 |
| Link filtrado por situação | tela | hoje o link abre só canal, marca e detalhe | a tela passar a ler `?situacao=` da URL, para o botão abrir já em "vence hoje" |

## R1 — Report diário das 8h

Uma mensagem por dia (chave `report:<dia>`), sobre **ontem** (dia fechado,
Brasília):

1. **Linha de abertura:** "Ontem (qui, 05/11): R$ X de GMV nas marcas,
   N avanços, M problemas."
2. **GMV por marca:** total dos canais, % da meta do dia e variação contra o
   mesmo dia da semana anterior.
3. **Mês até ontem:** realizado ÷ meta acumulada até ontem (ritmo) e % da
   meta do mês.
4. **Avanços:**
   * marca que bateu a meta do dia (≥ 100%);
   * marca que cresceu mais de 15% contra o mesmo dia da semana anterior
     (piso de R$ 10 mil na base);
   * mês no ritmo da meta (≥ 100%);
   * LDR: contas na meta (N de M);
   * Kokeshi com reputação no verde e tudo dentro do limite.
5. **Problemas:**
   * 🔴 LDR acima do teto; ⚠️ LDR entre a meta e o teto;
   * 🔴/⚠️ sinais da Kokeshi (A3);
   * 🔴 marca abaixo de 70% da meta do dia; ⚠️ entre 70% e 80%;
   * ⚠️ queda de mais de 20% contra o mesmo dia da semana anterior (piso de
     R$ 10 mil);
   * ⚠️ mês abaixo de 90% do ritmo da meta;
   * ⚠️ canal sem GMV ontem (carga atrasada).

Meta do dia = meta mensal da aba Metas × peso do dia na curva do canal.
A curva é a mesma de `apps/web/src/lib/metas-curva.ts`: nov/26 para ML e
Shopee; sem curva, todos os dias pesam igual. Só os canais com meta entram no
"% da meta". O GMV vem de `marts.fact_marketplace_daily_performance`, a mesma
tabela da Gerencial.

## R2 — Robô de anúncios por estoque

As regras (plano da Nath, 02/12/2026) e as ações ficam no Airflow, onde estão os tokens dos
marketplaces (`src/marketplace_tower/estoque_anuncios/` no goca-airflow). O DAG manda o resultado
pronto; a Torre só valida e monta a DM. Destinatários próprios em `ANUNCIOS_ESTOQUE_DESTINATARIOS`
(começa só com o dono da Torre). Uma DM por dia e modo (`simulacao` ou `real`).

**Histórico:** antes da DM, o POST grava o relatório inteiro em `audit.robo_anuncios_relatorio`
(migration 053; um por dia+modo, o último envio vence; `simular=true` não grava; falha de banco só é
logada e a DM sai igual). `GET /api/v1/robo-anuncios` (`desde`, `ate`, `canal`, `marca`, `modo`, `busca`)
devolve contagens e linhas por dia, e o MCP da Torre expõe isso na tool `torre_robo_anuncios`
(desligou/religou/alertou/não tocou, por dia, canal e marca). A fase 2 do robô manda também
`religar` e `nao_tocou` (opcionais no schema); com elas a DM ganha a seção "Religou" e o contador de não tocados.
**Consulta por produto:** o relatório também traz `demais` (opcional), os outros produtos do TikTok que
o robô avaliou e não entraram em nenhuma lista (cobertura ok, zerado, sem base de venda). Não aparece na
mensagem: existe para o agente responder por produto e questionar uma ordem com número ("por que tirar,
se tem 1.139 em estoque e 17 dias de venda?"). `GET /api/v1/robo-anuncios?busca=40159` filtra todas as
seções pelo SKU exato ou por parte do nome (vários separados por vírgula); na tool do MCP é `busca`.

**Canal do projeto (03/12/2026):** o TikTok é o primeiro canal em que o robô age sozinho, então na
fase inicial tudo dele vai também para o `#proj-ttk-liga-desliga` (id em `ANUNCIOS_ESTOQUE_CANAL_TIKTOK`,
padrão no `config.py`; o bot Torre precisa ser membro do canal):

- **Relatório do dia:** o mesmo POST posta no canal o recorte TikTok (desligou, religou, não conseguiu,
  em risco), uma vez por chave (dia + modo + o que foi feito). DM e canal são independentes: se
  um falhar o outro sai e a rota responde 502, para o DAG tentar de novo.
- **Formato (03/12):** abertura + uma tabela Markdown (bloco `markdown` do Slack) com situação, SKU,
  nome do produto (vem do Bling pelo Airflow, sem código de barras nem prateleira), marca, estoque,
  venda/dia e quando acaba; a coluna Obs. explica kit arrastado, saída somada e o que o robô não tocou.
  Uma tabela só por mensagem. O layout antigo em tópicos vai junto como reserva: se o Slack recusar o
  bloco novo, é ele que sai (`slack_dm._postar`).
- **Sem rodapé (03/12, usuário: "não mande isso"):** os contadores do dia (zerados, ok, sem venda
  suficiente) e os avisos do Airflow (kits pela API ou tabela antiga, curva ABC pela cópia, status não
  lido, carga atrasada) não vão mais para o Slack, nem na DM nem no canal. Continuam gravados no
  histórico (`audit.robo_anuncios_relatorio`) e aparecem no MCP `torre_robo_anuncios`.
- **O que entra no lugar do rodapé:** o Airflow separa o que quem lê precisa saber. `sem_acao` é o
  motivo de nada ter sido executado num dia de valer (Bling atrasado, sem curva, teto) e vira a
  primeira frase ("Hoje não mexi em nada: o estoque do Bling está atrasado."). `recados` são frases
  que entram logo abaixo da abertura: produtos travados por ordem, anúncios que seguem desligados
  pelo robô, ações aceitas pelo canal que ainda não aparecem no status.
- **Tabela longa:** o Slack mostra umas 8 linhas e recolhe o resto ("Abrir tabela completa"). Acima
  disso a mensagem leva uma nota dizendo quantas linhas são. As linhas vão na ordem do número da
  coluna "Acaba em" (na saída somada, o da soma).
- **Disparo manual:** rodada disparada à mão no Airflow manda `rodada` no relatório, que entra na chave
  anti-repetição. Quem pediu a rodada recebe a mensagem de novo; a das 8h e o retry dela não duplicam.
- **Erro:** se a task do Airflow parar em qualquer etapa (inclusive timeout), ela chama
  `POST /api/v1/alertas/anuncios-estoque/erro` com a etapa, a tentativa e se já podia ter mexido em
  anúncio. Uma mensagem por tentativa.
- **Vigia:** o aviso de erro não pega o robô que nem roda (DAG pausado, worker morto, Airflow fora). O
  cron `/cron/vigia-robo-anuncios` do gatilho chama `POST /api/v1/alertas/anuncios-estoque/vigia` às
  9h30: se não há relatório de hoje no histórico, avisa o canal, uma vez por dia. Sem conseguir ler o
  histórico responde 503 e não alarma.

## Ordens ao robô de anúncios pelo Slack (03/12/2026)

Pedido do usuário: o bot também recebe ordem no `#proj-ttk-liga-desliga`, de quem está autorizado
(`ANUNCIOS_ESTOQUE_ORDENS_AUTORIZADOS`, ids do Slack; padrão no `config.py`: João Gabriel, Nathalia
Pinheiro e Pedro Lucas Amorim), executa no TikTok e responde na thread. E tem que ser inteligente
(usuário, 03/12): entender o estoque e a venda do produto e questionar a ordem antes de agir.

| Pedido | O que faz |
|---|---|
| `@Torre retirar 40159` | tira do ar no TikTok e deixa fora até alguém mandar voltar |
| `@Torre voltar 40159` | volta ao ar; o robô das 8h não desliga de novo sozinho |
| `@Torre liberar 40159` | devolve o produto ao robô, que volta a decidir pelo estoque |

- **Quem conversa é o agente** (app `torre-slack-bot` no GoDeploy), na hora e em linguagem livre
  ("tira o 40159 do ar", "pode voltar o kit de hidratação?"). Antes de responder ele consulta o robô
  (`torre_robo_anuncios` com `busca`): estoque, venda por dia, dias de cobertura e o que o robô faria
  com o produto hoje. Se o pedido não bate com os dados (tirar do ar um produto com 17 dias de
  estoque, voltar um zerado), diz isso com os números e pergunta o motivo. Se falta algo (código,
  marca), pergunta. Marketplace ele não pergunta: só o TikTok executa, e ele explica por quê.
- **Só o clique vale:** a resposta do agente termina com um cartão ("Tirar do ar no TikTok: `40159`")
  e os botões Confirmar e Cancelar. Texto no canal nunca executa nada. Quem clica responde pela
  ordem e precisa estar na lista de autorizados: quem não está é avisado na hora pelo agente (só a
  pessoa vê, e o cartão segue valendo), e a Torre confere de novo antes de executar. O cartão vale
  por 6 horas; depois disso é pedir de novo, para a análise sair com os números de agora.
- **Como funciona:** o clique vira uma resposta do bot na thread ("Recebi..."), com a ordem na
  `metadata` (`torre_ordem_anuncio`, estado `recebida`: `ordem` = ts do cartão, `usuario`, `acao`,
  `skus`, `marca`). O DAG `marketplace_estoque_anuncios_ordens` (Airflow, a cada 5 min) chama
  `POST /api/v1/alertas/anuncios-estoque/ordens`: a Torre lê as threads com resposta nas últimas 6 h,
  confere cada confirmação (escrita pelo próprio bot, bem formada, de alguém autorizado) e devolve as
  pendentes. O DAG age e chama `POST .../ordens/resultado`, que vira a resposta final na thread; se
  mexeu em anúncio, a resposta vai também para o canal. Sem evento do Slack nem segredo novo na API.
  Tempo entre o clique e o resultado: até 5 min.
- **Onde pedir:** mensagem solta no canal ou resposta dentro de uma thread (por exemplo, respondendo ao
  relatório do dia). As respostas ficam sempre na mesma thread.
- **Estado:** fica na `metadata` das respostas do bot na thread (recebida, feita, recusada). Dois
  cliques no mesmo cartão são uma ordem só. Metadata em mensagem que não foi escrita pelo bot é
  ignorada (ninguém forja uma confirmação com um token próprio).
- **A ordem manda sobre a regra:** o anúncio mexido por ordem fica travado (Variable
  `ROBO_ANUNCIOS_TRAVAS` no Airflow) e o robô das 8h não toca nele até mandarem liberar. Os travados
  vão todo dia nos avisos do relatório (histórico e MCP) e na mensagem do Slack, logo abaixo da
  abertura (campo `recados`).
- **Cuidados:** só TikTok; só mexe no anúncio cujo status leu; banido/em revisão não é tocado; não
  tira do ar um anúncio inteiro por causa de uma variação quando as outras têm saldo.
- **Modo:** `"ordens_modo"` na Variable `ROBO_ANUNCIOS_CFG`: `simulacao` (padrão: responde o que faria,
  não mexe) ou `real`.

## Formato das mensagens

As DMs usam blocos do Slack (Block Kit, montados em `app/services/slack_blocks.py`):

* **título** curto e uma linha de resumo. O campo `text` da mensagem é esse
  resumo, que é o que aparece na notificação;
* **um grupo por canal**, com 🔴 por marca e números curtos (`%` e
  "atrasados de total");
* **um botão em cada grupo** que abre a Torre já filtrada:

| Grupo | Link |
|---|---|
| LDR | `/expedicao?channel=<canal>` (+ `&marca=<marca>` quando é uma só) |
| Vencidos | `/expedicao?channel=<canal>&visao=detalhe` |
| Performance oficial | `/performance-contas?canal=<shopee\|mercado_livre\|tiktok>&brands=<marca>` |
| Report | `/metas`; atalhos Metas, Expedição e Performance no fim |

* **notas** curtas em `context` (prazo reconstruído, definição da LDR, canais
  com meta);
* **report:** números do dia em duas colunas e uma bola por marca, conforme o
  % da meta do dia: 🟢 ≥100%, 🟡 ≥80%, 🟠 ≥70%, 🔴 <70%.

`?simular=true` devolve `mensagem` (o resumo) e `blocos` (o JSON). Para ver o
desenho, cole os blocos no Block Kit Builder (app.slack.com/block-kit-builder).

## Testar sem mandar nada

Todas as rotas aceitam `?simular=true`: avaliam e devolvem a mensagem sem
enviar. Exigem o header `X-Alerta-Token` (o segredo `ALERTA_WEBHOOK_SECRET`).

## No ar (05/11/2026)

* `SLACK_BOT_TOKEN` (bot "torre", app `A0CDDSL102W`) está no Render. Sem ele, as
  rotas respondem 503 "Envio nao configurado.".
* Os crons estão ligados no GoDeploy `04cc2f20` (tabela acima). Para diagnosticar,
  use os logs do app: a linha `api=<status> enviados=… ja_tinham=…`.
