/**
 * Contrato MINIMO de `GET /api/v1/robo-anuncios` (`robo_anuncios_historico.consultar` em apps/api).
 * So' o que a tool le. As contagens e os filtros por canal/marca ja' vem calculados pela API.
 */
import { z } from "zod";

const optNum = z.number().finite().nullish();
const optStr = z.string().nullish();
const num = z.number().finite();

export const ROBO_CANAIS = ["ml", "shopee", "tiktok"] as const;
export const ROBO_MODOS = ["simulacao", "real"] as const;
export const ROBO_SECOES = ["desligar", "religar", "alertar", "variacao_baixa", "nao_tocou"] as const;

const linha = z.object({
  marca: z.string(),
  canal: z.string(),
  sku: z.string(),
  curva: optStr,
  estoque: optNum,
  x: optNum,
  cobertura: optNum,
  motivo: optStr,
  anuncios: z.array(z.string()).nullish(),
});

export type RoboLinha = z.infer<typeof linha>;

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
      contagens: porSecao(num).extend({ zerados: num, sem_base: num, ok: num }),
      linhas: porSecao(z.array(linha)),
      cortadas: z.record(z.string(), num).nullish(),
      avisos: z.array(z.string()),
    }),
  ),
  dias_sem_relatorio: z.array(z.string()),
  avisos: z.array(z.string()),
});
