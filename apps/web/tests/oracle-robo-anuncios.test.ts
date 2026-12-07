// torre_robo_anuncios — fixtures FICTICIAS; a forma espelha `robo_anuncios_historico.consultar` (apps/api).
import { test } from "node:test";
import assert from "node:assert/strict";

import { OracleToolError } from "../src/server/oracle/errors.ts";
import { TorreClient } from "../src/server/oracle/torre-client.ts";
import { roboAnunciosTool } from "../src/server/oracle/tools-robo-anuncios.ts";
import { FIXED_NOW } from "./oracle-fixtures.ts";

const linha = (o: Record<string, unknown>) => ({
  marca: "apice", canal: "tiktok", sku: "20563", curva: "AA", estoque: 1643, x: 897.8, cobertura: 1.83,
  motivo: "cobertura abaixo de 2 dias", anuncios: ["1731"], ...o,
});

const vazias = { desligar: [], religar: [], alertar: [], variacao_baixa: [], nao_tocou: [], demais: [] };

const RESP = {
  desde: "2026-11-30", ate: "2026-12-02", canal: null, marca: null, modo: null,
  dias: [
    {
      dia: "2026-12-01", modo: "simulacao", recebido_em: "2026-12-01 11:00:02",
      contagens: { desligar: 2, religar: 0, alertar: 1, variacao_baixa: 0, nao_tocou: 1, demais: 0, zerar_proprio: 1, devolver_proprio: 0, zerados: 186, sem_base: 415, ok: 915 },
      linhas: {
        ...vazias,
        desligar: [linha({}), linha({ sku: "KIT069", curva: "A", x: 305.4, cobertura: 5.4, motivo: "componente 20563 desligado no canal" })],
        alertar: [linha({ sku: "B1", canal: "ml", curva: null, cobertura: 4.2, motivo: "cobertura abaixo de 5 dias" })],
        nao_tocou: [linha({ sku: "N1", estoque: null, x: null, cobertura: null, motivo: "pausa manual" })],
      },
      cortadas: {},
      avisos: ["73 kits sem composição"],
    },
    {
      dia: "2026-12-02", modo: "real", recebido_em: "2026-12-02 11:00:01",
      contagens: { desligar: 30, religar: 0, alertar: 0, variacao_baixa: 0, nao_tocou: 0, demais: 0, zerados: 1, sem_base: 2, ok: 3 },
      linhas: { ...vazias, desligar: [linha({ sku: "S1" })] },
      cortadas: { desligar: 29 },
      avisos: [],
    },
  ],
  dias_sem_relatorio: ["2026-11-30"],
  avisos: [],
};

type Env = { meta: Record<string, any>; data: any };

async function run(payload: unknown, args: Record<string, unknown> = {}, calls: URL[] = []): Promise<Env> {
  const fetchImpl = (async (input: RequestInfo | URL) => {
    calls.push(new URL(input.toString()));
    return new Response(JSON.stringify(payload), { status: 200, headers: { "content-type": "application/json" } });
  }) as unknown as typeof fetch;
  const client = new TorreClient({ baseUrl: "https://mktplace-api-6wif.onrender.com", fetchImpl });
  const res = await roboAnunciosTool.run(args, { client, now: () => FIXED_NOW });
  roboAnunciosTool.config.outputSchema.parse(res.structuredContent);
  return res.structuredContent as Env;
}

test("robo_anuncios: GET com desde/ate/canal/marca/modo e max_linhas = limite; contagens da API passam intactas", async () => {
  const calls: URL[] = [];
  const env = await run(RESP, { desde: "2026-11-30", ate: "2026-12-02", canal: "tiktok", marca: "apice", modo: "simulacao", limite: 5 }, calls);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].pathname, "/api/v1/robo-anuncios");
  const q = Object.fromEntries(calls[0].searchParams);
  assert.deepEqual(q, { desde: "2026-11-30", ate: "2026-12-02", canal: "tiktok", marca: "apice", modo: "simulacao", max_linhas: "5" });
  const [d1, d2] = env.data.dias;
  assert.deepEqual(d1.contagens, RESP.dias[0].contagens, "contagem vem da API, nao e' recalculada");
  assert.equal(d2.contagens.desligar, 30, "contagem completa mesmo com linha cortada");
  assert.deepEqual(d2.linhas_cortadas, { desligar: 29 });
  assert.deepEqual(d1.linhas.desligar.map((l: any) => l.sku), ["20563", "KIT069"], "ordem preservada");
  assert.equal(d1.linhas.desligar[0].venda_diaria_x, 897.8);
  assert.equal(d1.linhas.desligar[0].cobertura_dias, 1.83);
  assert.equal(env.meta.period.start, "2026-11-30");
  assert.equal(env.meta.returned_count, 5);
});

test("robo_anuncios: sem parametros nada vai alem do limite padrao 20 (datas ficam por conta da API)", async () => {
  const calls: URL[] = [];
  await run(RESP, {}, calls);
  assert.deepEqual(Object.fromEntries(calls[0].searchParams), { max_linhas: "20" });
});

test("robo_anuncios: busca vai para a API e o produto saudavel vem em `demais`, com nome", async () => {
  const calls: URL[] = [];
  const saudavel = linha({ sku: "40159", nome: "Kit Hidratação Completa", marca: "kokeshi", curva: "A", estoque: 1139, x: 68, cobertura: 16.75, motivo: "cobertura ok" });
  const dia = { ...RESP.dias[0], contagens: { ...RESP.dias[0].contagens, desligar: 0, alertar: 0, nao_tocou: 0, demais: 1 }, linhas: { ...vazias, demais: [saudavel] } };
  const env = await run({ ...RESP, dias: [dia] }, { busca: " 40159 ", canal: "tiktok" }, calls);
  assert.deepEqual(Object.fromEntries(calls[0].searchParams), { canal: "tiktok", max_linhas: "20", busca: "40159" });
  const [l] = env.data.dias[0].linhas.demais;
  assert.deepEqual([l.sku, l.produto, l.estoque, l.venda_diaria_x, l.cobertura_dias, l.motivo], ["40159", "Kit Hidratação Completa", 1139, 68, 16.75, "cobertura ok"]);
  assert.equal(env.data.dias[0].contagens.demais, 1);
  assert.equal(env.meta.filters_applied.busca, "40159");
  assert.ok(env.data.limitations.some((x: any) => x.topic === "robo_anuncios_demais" && /NAO entraram/.test(x.description)));
  assert.match(roboAnunciosTool.config.description ?? "", /busca/);
});

test("robo_anuncios: API de antes da secao `demais` (janela de deploy) segue lida, com demais vazio", async () => {
  const antigo = (d: any) => {
    const { demais: _c, ...contagens } = d.contagens;
    const { demais: _l, ...linhas } = d.linhas;
    return { ...d, contagens, linhas };
  };
  const env = await run({ ...RESP, dias: RESP.dias.map(antigo) });
  assert.deepEqual(env.data.dias.map((d: any) => [d.contagens.demais, d.linhas.demais.length]), [[0, 0], [0, 0]]);
  assert.equal(env.data.dias[0].linhas.desligar[0].produto, null, "linha antiga sem nome: produto nulo, nunca inventado");
});

test("robo_anuncios: ausencia continua ausencia; dia sem relatorio e simulacao sao ditos", async () => {
  const env = await run(RESP);
  const n1 = env.data.dias[0].linhas.nao_tocou[0];
  assert.deepEqual([n1.estoque, n1.venda_diaria_x, n1.cobertura_dias, n1.motivo], [null, null, null, "pausa manual"]);
  assert.deepEqual(env.data.dias_sem_relatorio, ["2026-11-30"]);
  assert.ok(env.meta.warnings.some((w: string) => /2026-11-30/.test(w) && /nao e' zero/.test(w)));
  assert.ok(env.meta.warnings.some((w: string) => /simulacao/.test(w) && /nenhum anuncio/.test(w)));
  assert.ok(env.meta.warnings.some((w: string) => /cortadas/.test(w)));
  assert.ok(env.data.limitations.some((l: any) => l.topic === "robo_anuncios_simulacao"));
  assert.ok(env.data.limitations.some((l: any) => l.topic === "robo_anuncios_onde_age" && /Full/.test(l.description)));
});

test("robo_anuncios: nenhum relatorio no periodo -> lista vazia, aviso, sem fingir zero", async () => {
  const env = await run({ ...RESP, dias: [], dias_sem_relatorio: ["2026-11-30", "2026-12-01", "2026-12-02"] });
  assert.deepEqual(env.data.dias, []);
  assert.equal(env.data.dias_sem_relatorio.length, 3);
});

test("robo_anuncios: entrada estrita falha antes do GET", async () => {
  const calls: URL[] = [];
  for (const bad of [
    { canal: "site" }, { marca: "gocase" }, { modo: "outro" }, { desde: "02/12/2026" }, { ate: "2026-02-31" },
    { limite: 0 }, { limite: 101 }, { limite: 1.5 }, { sku: "x" }, { marca: ["apice"] }, { busca: "x" }, { busca: "y".repeat(121) },
  ]) {
    await assert.rejects(() => run(RESP, bad as Record<string, unknown>, calls), `${JSON.stringify(bad)} deveria falhar`);
  }
  assert.equal(calls.length, 0);
});

test("robo_anuncios: contrato quebrado vira INVALID_UPSTREAM_RESPONSE", async () => {
  for (const quebrado of [
    { ...RESP, dias: [{ ...RESP.dias[0], modo: "teste" }] },
    { ...RESP, dias: [{ ...RESP.dias[0], contagens: { ...RESP.dias[0].contagens, desligar: "2" } }] },
    { ...RESP, dias: [{ ...RESP.dias[0], linhas: { desligar: [] } }] },
    { ...RESP, dias_sem_relatorio: "nenhum" },
  ]) {
    await assert.rejects(
      () => run(quebrado),
      (e: unknown) => e instanceof OracleToolError && e.category === "INVALID_UPSTREAM_RESPONSE",
    );
  }
});

test("robo_anuncios: o client so' aceita desde/ate/canal/marca/modo/max_linhas/busca nesta rota", async () => {
  const calls: URL[] = [];
  const fetchImpl = (async (i: RequestInfo | URL) => (calls.push(new URL(i.toString())), new Response("{}"))) as unknown as typeof fetch;
  const client = new TorreClient({ baseUrl: "https://mktplace-api-6wif.onrender.com", fetchImpl });
  for (const p of [{ brand: "apice" }, { brands: "apice" }, { sku: "x" }, { limite: 5 }]) {
    await assert.rejects(() => client.get("roboAnuncios", p as never), (e: unknown) => e instanceof OracleToolError);
  }
  assert.equal(calls.length, 0);
});

test("robo_anuncios: descricao em pt-BR traz as regras do robo e a fase simulacao; sem dado pessoal", async () => {
  const d = roboAnunciosTool.config.description ?? "";
  assert.match(d, /simulacao/);
  assert.match(d, /40%/);
  assert.match(d, /2 dias/);
  assert.match(d, /1,5 dia/);
  assert.match(d, /zerar_proprio/);
  assert.match(d, /so' religa o que o proprio robo desligou/);
  assert.match(d, /variacao_baixa/);
  const env = await run(RESP);
  assert.match(env.meta.metric_definition, /X congelado/);
  assert.doesNotMatch(JSON.stringify(env.data), /buyer|comprador|cpf|nickname/i);
});
