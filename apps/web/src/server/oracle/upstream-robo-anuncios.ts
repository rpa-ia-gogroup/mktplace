/**
 * Contrato MINIMO de `GET /api/v1/robo-anuncios` (`robo_anuncios_historico.consultar` em apps/api).
 * So' o que a tool le. As contagens e os filtros por canal/marca ja' vem calculados pela API.
 */
import { z } from "zod";

const optNum = z.number().finite().nullish();
const optStr = z.string().nullish();
const num = z.number().finite();

export const ROBO_CANAIS = ["ml", "shopee", "tiktok"] as const;
export const ROBO_MODOS = ["simulacao", "lista", "real"] as const;
/** `demais` = os outros produtos do TikTok, fora de qualquer lista (cobertura ok, zerado, sem base). */
export const ROBO_SECOES = ["desligar", "religar", "alertar", "variacao_baixa", "nao_tocou", "demais", "zerar_proprio", "devolver_proprio"] as const;

const linha = z.object({
  marca: z.string(),
  canal: z.string(),
  sku: z.string(),
  nome: optStr,
  curva: optStr,
  estoque: optNum,
  x: optNum,
  cobertura: optNum,
  motivo: optStr,
  anuncios: z.array(z.string()).nullish(),
});

export type RoboLinha = z.infer<typeof linha>;

/** Acao feita de verdade num anuncio (etapa 2: TikTok primeiro). */
const execucao = z.object({
  marca: z.string(),
  canal: z.string(),
  anuncio: z.string(),
  acao: z.enum(["desligar", "religar", "zerar_proprio", "devolver_proprio"]),
  resultado: z.string(),
  skus: z.array(z.string()),
});

export type RoboExecucao = z.infer<typeof execucao>;

const porSecao = <T extends z.ZodType>(t: T) => z.object(Object.fromEntries(ROBO_SECOES.map((s) => [s, t])) as Record<(typeof ROBO_SECOES)[number], T>);

export const roboAnunciosContract = z.object({
  desde: z.string(),
  ate: z.string(),
  canal: optStr,
  marca: optStr,
  modo: optStr,
  dias: z.array(
    z.object({
      dia: z.string(),
      modo: z.enum(ROBO_MODOS),
      recebido_em: optStr,
      // `demais` com padrao: a API de antes desta secao (janela de deploy) nao a manda.
      contagens: porSecao(num).extend({ demais: num.default(0), zerar_proprio: num.default(0), devolver_proprio: num.default(0), zerados: num, sem_base: num, ok: num }),
      linhas: porSecao(z.array(linha)).extend({ demais: z.array(linha).default([]), zerar_proprio: z.array(linha).default([]), devolver_proprio: z.array(linha).default([]) }),
      cortadas: z.record(z.string(), num).nullish(),
      avisos: z.array(z.string()),
      executado: z.array(execucao).nullish(),
    }),
  ),
  dias_sem_relatorio: z.array(z.string()),
  avisos: z.array(z.string()),
});
