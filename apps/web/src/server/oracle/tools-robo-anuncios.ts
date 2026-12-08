/**
 * torre_robo_anuncios — historico do robo que desliga/religa anuncios por cobertura de estoque.
 *
 * FONTE: o relatorio que o DAG do Airflow manda todo dia as 8h (um por dia e modo), guardado na
 * Torre. TODA a conta (contagens, filtro por canal/marca, dias sem relatorio) e' feita na API;
 * aqui so' se valida o contrato, se limpa o texto e se declara o que falta.
 * Fase atual: simulacao — `modo = simulacao` e' o que o robo FARIA, nada foi mexido no anuncio.
 */
import { z } from "zod";

import { buildEnvelope } from "./envelope.ts";
import type { Limitation } from "./limitations.ts";
import { BRANDS, isoDate } from "./schemas.ts";
import { envelopeSchema, limitationSchema, ok, safeText, safeTexts, type OracleTool } from "./tool-kit.ts";
import { parseUpstream } from "./upstream.ts";
import { ROBO_CANAIS, ROBO_MODOS, ROBO_SECOES, roboAnunciosContract, type RoboLinha } from "./upstream-robo-anuncios.ts";

export const ROBO_MAX_LIMIT = 100;

export const roboAnunciosInput = z
  .object({
    desde: isoDate.optional(),
    ate: isoDate.optional(),
    canal: z.enum(ROBO_CANAIS).optional(),
    marca: z.enum(BRANDS).optional(),
    modo: z.enum(ROBO_MODOS).optional(),
    busca: z.string().trim().min(2).max(120).optional(),
    limite: z.number().int().min(1).max(ROBO_MAX_LIMIT).default(20),
  })
  .strict();

export const ROBO_SIMULACAO: Limitation = {
  topic: "robo_anuncios_simulacao",
  scope: "Robo de anuncios — fase atual",
  description:
    "Modos: 'simulacao' = o que ele faria, nada mexido; 'lista' = teste: so' anuncios com SKU da lista de teste sao mexidos (TikTok primeiro); 'real' = executa. As secoes (desligar, religar...) sao sempre o PLANO do dia; o que foi feito de verdade esta em `executado` (por anuncio, resultado ok ou erro). Para 'quantos desligou de verdade', conte `executado` com resultado ok.",
};

export const ROBO_ONDE_AGE: Limitation = {
  topic: "robo_anuncios_onde_age",
  scope: "Robo de anuncios — onde ele age de verdade",
  description:
    "So' o TikTok executa (modo lista ou real): no TikTok nao ha Full, entao desligar o anuncio so' tira o estoque proprio de venda; desligar = desativar o produto inteiro (todas as variacoes), religar = ativar (pode passar por revisao do TikTok). Shopee e ML nao pausam: la' o anuncio do Full e' o MESMO do estoque proprio e pausar derruba o Full junto (testado em 02/12/2026). Nas marcas configuradas (kokeshi desde 08/12) o robo zera so' o estoque PROPRIO do anuncio do Full (o Full segue vendendo) e devolve quando o estoque volta: acao zerar_proprio/devolver_proprio em executado; item reservado em campanha na Shopee nao da para zerar e vai para alertar. Nao ha limite de acoes por dia; com o estoque do Bling atrasado (>36h) ou sem a curva ABC nada e' executado.",
};

export const ROBO_SEM_RELATORIO: Limitation = {
  topic: "robo_anuncios_dia_sem_relatorio",
  scope: "Robo de anuncios — historico",
  description:
    "O historico so' existe a partir do dia em que a Torre passou a guardar o relatorio. Dia em 'dias_sem_relatorio' = o robo nao enviou (ou e' anterior ao historico): nao e' zero SKU desligado.",
};

export const ROBO_FILTRO: Limitation = {
  topic: "robo_anuncios_filtro_contagens",
  scope: "Robo de anuncios — filtro",
  description:
    "Com canal, marca ou busca, as contagens de desligar/religar/alertar/variacao_baixa/nao_tocou/demais e as linhas sao so' do recorte; zerados, sem_base e ok sao do dia inteiro (o robo nao os separa).",
};

export const ROBO_DEMAIS: Limitation = {
  topic: "robo_anuncios_demais",
  scope: "Robo de anuncios — produtos fora das listas",
  description:
    "'demais' sao os outros produtos do TikTok que o robo avaliou e NAO entraram em nenhuma lista: o motivo diz a situacao ('cobertura ok', 'sem estoque no Bling', 'so' N dia(s) valido(s)' = quase nao vende). Nao e' risco nem acao. So' existe para o TikTok e a partir do dia em que o robo passou a enviar; produto ausente de todas as secoes = sem leitura, nao e' estoque zero.",
};

const secoes = <T extends z.ZodType>(t: T) =>
  z.object(Object.fromEntries(ROBO_SECOES.map((s) => [s, t])) as Record<(typeof ROBO_SECOES)[number], T>);

const linhaOut = z.object({
  marca: z.string(),
  canal: z.string(),
  sku: z.string(),
  produto: z.string().nullable(),
  curva: z.string().nullable(),
  estoque: z.number().nullable(),
  venda_diaria_x: z.number().nullable(),
  cobertura_dias: z.number().nullable(),
  motivo: z.string().nullable(),
  anuncios: z.array(z.string()),
});

const roboOutput = envelopeSchema(
  z.object({
    desde: z.string(),
    ate: z.string(),
    dias: z.array(
      z.object({
        dia: z.string(),
        modo: z.enum(ROBO_MODOS),
        recebido_em: z.string().nullable(),
        contagens: secoes(z.number()).extend({ zerados: z.number(), sem_base: z.number(), ok: z.number() }),
        linhas: secoes(z.array(linhaOut)),
        /** Linhas que nao couberam no limite, por secao (as contagens seguem completas). */
        linhas_cortadas: z.record(z.string(), z.number()),
        avisos: z.array(z.string()),
        /** O que o robo fez DE VERDADE no dia (resultado "ok" ou "erro: ..."); vazio em simulacao. */
        executado: z.array(
          z.object({
            marca: z.string(),
            canal: z.string(),
            anuncio: z.string(),
            acao: z.string(),
            resultado: z.string(),
            skus: z.array(z.string()),
          }),
        ),
      }),
    ),
    dias_sem_relatorio: z.array(z.string()),
    limitations: z.array(limitationSchema),
  }),
);

function linhaDe(l: RoboLinha): z.infer<typeof linhaOut> {
  return {
    marca: l.marca,
    canal: l.canal,
    sku: safeText(l.sku, 80) ?? "",
    produto: safeText(l.nome, 120),
    curva: safeText(l.curva, 4),
    estoque: l.estoque ?? null,
    venda_diaria_x: l.x ?? null,
    cobertura_dias: l.cobertura ?? null,
    motivo: safeText(l.motivo, 200),
    anuncios: safeTexts(l.anuncios, 40),
  };
}

export const roboAnunciosTool: OracleTool = {
  name: "torre_robo_anuncios",
  config: {
    title: "Robo de anuncios: o que desligou, religou e alertou por estoque",
    description: [
      "Use para perguntas sobre o robo que desliga/religa anuncios por cobertura de estoque: quantos/quais SKUs desligou ou desligaria e por que, religou, alertas, nao tocados (pausa manual, banido, status nao lido).",
      "Modo 'simulacao' = o que faria, nada mexido; 'lista' = teste com SKUs escolhidos (so' eles mexidos); 'real' = executa. O que foi feito de verdade vem em executado (por anuncio: acao, resultado ok/erro, skus).",
      "Entrada: desde/ate (AAAA-MM-DD; padrao ultimos 7 dias, maximo 31), canal opcional (ml, shopee ou tiktok), marca opcional, modo opcional (simulacao, lista ou real; padrao todos), busca opcional, limite de linhas por secao e por dia (1-100, padrao 20).",
      "Para UM produto ('como esta' o 40159', 'tem estoque para ficar no ar', pedido de tirar/voltar anuncio): passe `busca` com o SKU exato ou parte do nome (varios separados por virgula). Devolve a situacao dele em cada dia: em qual secao esta', estoque (Bling), venda_diaria_x no canal e cobertura_dias. A secao `demais` traz os produtos do TikTok que NAO entraram em nenhuma lista (motivo 'cobertura ok' = estoque saudavel; 'sem estoque no Bling' = zerado; 'so' N dia(s) valido(s)' = quase nao vende), entao produto saudavel tambem aparece. Nao achou em secao nenhuma = sem leitura (nao e' estoque zero): peca para conferir o codigo.",
      "Para EXPLICAR por que um SKU saiu ou segue fora: a resposta esta' no `motivo`, nao na cobertura_dias da linha. Motivo com 'saida somada do X ... so' cobre N dia(s)' = o estoque e' do componente X, dividido entre o avulso e os kits que o levam: diga qual produto e' o X (nome), que somando tudo ele dura N dias e que este SKU caiu por ser o que mais gasta esse estoque; a cobertura_dias do proprio SKU pode parecer folgada e NAO e' o motivo. Sem o nome do X nas linhas, faca outra busca com o X. Se o X for o proprio SKU: o estoque dele e' dividido com os kits que o levam, e somando avulso e kits dura N dias. Motivo 'componente X desligado' = kit que cai junto com X. Fale simples para o time (estoque, vende por dia, dura N dias); nao use jargao interno como 'regua congelada', 'X congelado' ou 'saida somada'.",
      "Por dia e modo: contagens (desligar, religar, alertar, variacao_baixa, nao_tocou, demais, zerados, sem_base, ok) completas e as linhas filtradas por canal/marca/busca (marca, canal, sku, produto, curva, estoque, venda_diaria_x, cobertura_dias, motivo, anuncios). Dias sem relatorio vem em dias_sem_relatorio (nao e' zero).",
      "Regras do robo: cobertura = estoque Bling / venda diaria X (media dos 5 dias mais recentes com venda nos ultimos 14, ignorando dias abaixo de 40% da mediana e a Black 27-30/11); desliga abaixo de 1,5 dia (curva A/AA) ou 2 dias (B, C, sem curva; ate' 07/12 eram 2 e 3); alerta abaixo de 3 (A) ou 5 (demais); saida somada: o estoque de um SKU sai pelo avulso e por cada kit que o leva (venda do kit x quantidade no kit); se a soma nao cabe na regua no canal, desliga quem mais consome, um por vez, ate o resto caber, e os outros seguem no ar (motivo 'saida somada do X'); anuncio com varias variacoes so' desliga se todas cairem (senao 'variacao_baixa', segue no ar); estoque zerado so' avisa; religa com a mesma regua usando o X congelado do dia em que desligou (quem caiu pela saida somada volta quando o estoque cobre a saida somada daquele dia); so' religa o que o proprio robo desligou.",
      "Onde age: o TikTok desliga/religa de verdade (sem Full); na Shopee e no ML nada e' pausado (derrubaria o Full junto), mas nas marcas configuradas o robo zera/devolve so' o estoque proprio do anuncio do Full. Para 'o que fazer no TikTok hoje': use o relatorio mais recente com canal=tiktok — desligar = anuncios a pausar (campo anuncios; kit com motivo 'componente X' cai junto com X), alertar = acaba em poucos dias mas segue no ar (repor/acompanhar), nao_tocou = por que nao mexeu, executado = o que ja' foi feito. zerar_proprio = anuncio do Full: zera so' o estoque proprio, o Full segue vendendo; devolver_proprio = devolve o proprio quando o estoque volta.",
      "NAO use para estoque Full (use torre_estoque_full) nem para venda por SKU (torre_produtos_gap).",
    ].join(" "),
    inputSchema: roboAnunciosInput,
    outputSchema: roboOutput,
  },
  async run(args, deps) {
    const input = roboAnunciosInput.parse(args);
    const p = parseUpstream(
      roboAnunciosContract,
      await deps.client.get("roboAnuncios", {
        desde: input.desde,
        ate: input.ate,
        canal: input.canal,
        marca: input.marca,
        modo: input.modo,
        max_linhas: input.limite,
        busca: input.busca,
      }),
    );
    const dias = p.dias.map((d) => ({
      dia: d.dia,
      modo: d.modo,
      recebido_em: safeText(d.recebido_em, 40),
      contagens: d.contagens,
      linhas: Object.fromEntries(ROBO_SECOES.map((s) => [s, d.linhas[s].map(linhaDe)])) as Record<
        (typeof ROBO_SECOES)[number],
        ReturnType<typeof linhaDe>[]
      >,
      linhas_cortadas: d.cortadas ?? {},
      avisos: safeTexts(d.avisos, 300),
      executado: (d.executado ?? []).map((e) => ({
        marca: e.marca,
        canal: e.canal,
        anuncio: safeText(e.anuncio, 40) ?? "",
        acao: e.acao,
        resultado: safeText(e.resultado, 240) ?? "",
        skus: safeTexts(e.skus, 80),
      })),
    }));
    const returned = dias.reduce((n, d) => n + ROBO_SECOES.reduce((m, s) => m + d.linhas[s].length, 0), 0);
    const cortou = dias.some((d) => Object.keys(d.linhas_cortadas).length > 0);
    const warnings = [
      ...(p.dias.some((d) => d.modo === "simulacao")
        ? ["Modo 'simulacao' = o que o robo faria; nenhum anuncio foi realmente desligado ou religado."]
        : []),
      ...(p.dias_sem_relatorio.length
        ? [`Sem relatorio em ${p.dias_sem_relatorio.length} dia(s): ${p.dias_sem_relatorio.join(", ")} — nao e' zero.`]
        : []),
      ...(cortou ? [`Linhas cortadas em ${input.limite} por secao e por dia; as contagens sao completas.`] : []),
      ...safeTexts(p.avisos, 300),
    ];
    const env = buildEnvelope({
      period: { start: p.desde, end: p.ate, inclusive: true },
      filtersApplied: {
        canal: input.canal ?? null,
        marca: input.marca ?? null,
        modo: input.modo ?? null,
        busca: input.busca ?? null,
        limite: input.limite,
      },
      metricDefinition:
        "Relatorio diario do robo de anuncios por estoque (Airflow, 8h), guardado na Torre. Contagens e filtro por canal/marca calculados na API. Cobertura = estoque Bling / venda diaria X (media dos 5 dias mais recentes com venda nos ultimos 14, ignorando dias abaixo de 40% da mediana e a Black 27-30/11); desliga abaixo de 1,5 dia (curva A/AA) ou 2 dias (B, C, sem curva; ate' 07/12 eram 2 e 3); alerta abaixo de 3 (A) ou 5 (demais); se a saida somada de um SKU no canal (avulso + kits que o levam) nao cabe na regua, desliga quem mais consome ate o resto caber e os outros seguem no ar; anuncio com varias variacoes so' desliga se todas cairem (senao variacao_baixa); estoque zerado so' avisa; religa com a mesma regua usando o X congelado do dia em que desligou (quem caiu pela saida somada volta quando o estoque cobre a saida somada daquele dia); so' religa o que o proprio robo desligou. Execucao de verdade so' no TikTok (sem Full), em modo lista ou real; Shopee e ML seguem em simulacao.",
      refreshedAt: null,
      coverage: `${p.desde} a ${p.ate}; ${p.dias.length} relatorio(s), ${p.dias_sem_relatorio.length} dia(s) sem relatorio`,
      limit: input.limite,
      returnedCount: returned,
      warnings,
      data: {
        desde: p.desde,
        ate: p.ate,
        dias,
        dias_sem_relatorio: p.dias_sem_relatorio,
        limitations: [ROBO_SIMULACAO, ROBO_ONDE_AGE, ROBO_SEM_RELATORIO, ROBO_FILTRO, ROBO_DEMAIS],
      },
    });
    const ultimo = dias[dias.length - 1];
    const head = ultimo
      ? `Robo de anuncios ${p.desde} a ${p.ate}: ${dias.length} relatorio(s); ultimo (${ultimo.dia}, ${ultimo.modo}): ${ultimo.contagens.desligar} desligar, ${ultimo.contagens.religar} religar, ${ultimo.contagens.alertar} em alerta, ${ultimo.contagens.nao_tocou} nao tocados${ultimo.executado.length ? `; feito de verdade: ${ultimo.executado.filter((e) => e.resultado === "ok").length} ok de ${ultimo.executado.length}` : ""}.`
      : `Robo de anuncios ${p.desde} a ${p.ate}: nenhum relatorio guardado no periodo — nao trate como zero.`;
    return ok(head, env);
  },
};
