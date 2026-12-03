/**
 * Adapter read-only para a API FastAPI da Torre — SERVER-ONLY.
 *
 * Deliberadamente NAO reutiliza `src/lib/api-client.ts`: aquele modulo e' de
 * browser e tem fallback para dados mock. Um MCP que devolve mock e' pior do
 * que um MCP que falha, porque o numero inventado e' indistinguivel do real.
 *
 * Contrato (docs/ORACLE_MCP_PLAN.md secao 15):
 * - somente GET, somente caminhos LITERAIS deste arquivo;
 * - nenhuma URL, host ou path vem do modelo;
 * - UM timeout cobre a operacao inteira: resposta + leitura do corpo + parse;
 * - parametro interno desconhecido FALHA (typo nunca remove filtro em silencio);
 * - teto de tamanho medido em BYTES;
 * - exige `application/json`: corpo HTML (ex: 403 do WAF, que inclui o IP do
 *   solicitante) e' descartado sem nunca chegar ao modelo;
 * - zero retry; falha vira categoria sanitizada, nunca lista vazia silenciosa.
 */
import { isUsableBackendUrl } from "./access.ts";
import { toolError } from "./errors.ts";

/** Caminhos allowlisted. A chave e' o unico "endereco" que o resto do codigo conhece. */
export const ENDPOINTS = {
  overview: "/api/v1/performance/overview",
  brands: "/api/v1/performance/brands",
  trend: "/api/v1/performance/trend",
  canais: "/api/v1/performance/canais",
  quality: "/api/v1/performance/quality",
  produtosMl: "/api/v1/performance/produtos/ml",
  produtosTiktok: "/api/v1/performance/produtos/tiktok",
  produtosShopee: "/api/v1/performance/produtos/shopee",
  healthDatasource: "/api/v1/performance/health-datasource",
  // ATENCAO: regioes NAO vive sob /performance — verificado em producao no OM0.
  regioesSummary: "/api/v1/regioes/summary",
  regioesByUf: "/api/v1/regioes/by-uf",
  // MCP-COVERAGE-2 — superficies operacionais. Todas GET, todas agregadas.
  expedicao: "/api/v1/expedicao",
  expedicaoTrend: "/api/v1/expedicao/trend",
  expedicaoTiktok: "/api/v1/expedicao/tiktok",
  mlFulfillment: "/api/v1/performance/ml-fulfillment",
  shopeeFbs: "/api/v1/performance/shopee-fbs",
  shopeeFbsEstoque: "/api/v1/performance/shopee-fbs-estoque",
  // T-0080: estoque FISICO no CD do ML, por inventario (nao e' a modalidade).
  mlFullEstoque: "/api/v1/performance/ml-full-estoque",
  monitoramentoPreco: "/api/v1/performance/monitoramento-preco",
  // T-0080 P2: DRE gerencial mensal (tool torre_dre).
  dre: "/api/v1/dre",
  // MCP-AMPLIADO — o que o time pergunta ao bot da Torre. Todas GET, so' agregados.
  hojePorHora: "/api/v1/performance/hoje-por-hora",
  // `{mes}` e' o unico segmento dinamico; so' passa `AAAA-MM` valido (ver `get`).
  metas: "/api/v1/metas/{mes}",
  expedicaoMlLdr: "/api/v1/expedicao/ml/ldr",
  expedicaoShopeeLdr: "/api/v1/expedicao/shopee/ldr",
  performanceOficial: "/api/v1/expedicao/performance",
  cxAtendimento: "/api/v1/cx/atendimento",
  cxShopee: "/api/v1/cx/shopee",
  cxMercadoLivre: "/api/v1/cx/mercadolivre",
  cxTiktok: "/api/v1/cx/tiktok",
  fullSlowMoving: "/api/v1/performance/full-slow-moving",
  produtosGap: "/api/v1/performance/produtos-gap",
  roboAnuncios: "/api/v1/robo-anuncios",
} as const;

export type EndpointKey = keyof typeof ENDPOINTS;

/**
 * Parametros aceitos. Uma chave fora daqui e' ERRO, nao descarte silencioso:
 * um typo como `brand` no lugar de `brands` removeria o filtro e ampliaria a
 * consulta sem ninguem perceber.
 */
const ALLOWED_PARAMS = new Set([
  "channels",
  "brands",
  "date_from",
  "date_to",
  "ref_month",
  "compare",
  "granularity",
  "limit",
  "offset",
  "pareto_bucket",
  "brand",
  "uf",
]);

/**
 * MCP-COVERAGE-2 — allowlist POR ENDPOINT para as superficies operacionais.
 * Mais estrita que a global: `channel` vale na Expedicao e continua sendo typo
 * de `channels` no overview. De proposito FORA de todas as listas: `product_query` (precos), `accounts`/`shop_account`, `order_by`
 * e `offset` — texto livre, ou recorte/paginacao que o modelo nao escolhe.
 * Qualquer um deles falha antes do fetch.
 */
const OPERATIONAL_PARAMS: Partial<Record<EndpointKey, ReadonlySet<string>>> = {
  expedicao: new Set(["channel", "brands", "include_queue"]),
  expedicaoTrend: new Set(["channel", "brands", "window_hours"]),
  expedicaoTiktok: new Set(["event", "days", "brands"]),
  mlFulfillment: new Set(["brands", "date_from", "date_to"]),
  shopeeFbs: new Set(["brands", "date_from", "date_to"]),
  // `busca` (sku/nome, max 120) so' aqui: a rota do ML nao a tem, e o adapter filtra la'.
  shopeeFbsEstoque: new Set(["brands", "classificacoes", "somente_acao", "limite", "busca"]),
  // `ref_date` e `incluir_fora_do_full` ficam FORA: a tool le sempre a ultima
  // fotografia, so' de inventario Full, e sempre com `limite` (o default da
  // fonte e' 1000 linhas, perto do teto de bytes).
  mlFullEstoque: new Set(["brands", "limite"]),
  monitoramentoPreco: new Set([
    "marketplace", "brand", "status", "product_type", "observed_date", "limit",
  ]),
  // A rota le `channels` e `brands` como CSV (`Optional[str]`), nunca lista.
  dre: new Set(["ref_month", "channels", "brands"]),
  // `channels` e `brands` sao CSV (`Optional[str]`); `base` = pagos | realizados.
  hojePorHora: new Set(["channels", "brands", "base"]),
  metas: new Set(["mes"]),
  expedicaoMlLdr: new Set(["days", "brands"]),
  expedicaoShopeeLdr: new Set(["days", "brands"]),
  performanceOficial: new Set(["canal", "brands"]),
  cxAtendimento: new Set(["brands", "dias"]),
  cxShopee: new Set(["brands", "dias"]),
  cxMercadoLivre: new Set(["brands", "dias"]),
  cxTiktok: new Set(["brands", "dias"]),
  fullSlowMoving: new Set([]),
  produtosGap: new Set(["brand", "canal", "comparar", "limite"]),
  roboAnuncios: new Set(["desde", "ate", "canal", "marca", "modo", "max_linhas", "busca"]),
};

/** Endpoints cujos parametros sao CSV: lista repetida seria lida pela METADE. */
const CSV_ONLY_ENDPOINTS: ReadonlySet<EndpointKey> = new Set(["dre", "hojePorHora"]);

/**
 * Timeout POR ENDPOINT, acima do padrao de 8 s. `produtosGap` le o Data Mart pelo Metabase em
 * fila: depois de um reinicio da API a 1a consulta espera ~10 s da conexao direta antes do
 * Metabase (memoria datamart-via-metabase-fila), e a propria rota tem orcamento de ~8 s so' para
 * o TikTok. A rota responde sozinha com o TikTok `sem_dado` se estourar; 20 s cobre o pior caso.
 */
const ENDPOINT_TIMEOUT_MS: Partial<Record<EndpointKey, number>> = {
  produtosGap: 20_000,
};

/**
 * Teto de bytes POR ENDPOINT, acima do padrao. So' a DRE: o payload bruto de
 * um mes mede 417 KB (outubro/2026) e nunca chega ao modelo — a tool devolve
 * uma projecao compacta medida contra o proprio teto (`DRE_MAX_RESPONSE_BYTES`).
 */
const ENDPOINT_MAX_BYTES: Partial<Record<EndpointKey, number>> = {
  dre: 1024 * 1024,
  // A rota manda a serie de 60 dias por SKU: ~280-950 B por linha (medido em payload
  // sintetico). A tool devolve no maximo 25 itens; o teto so' evita derrubar a leitura.
  fullSlowMoving: 2 * 1024 * 1024,
  // `busca` no estoque ML varre ate' 1000 inventarios (default da rota), perto do teto padrao.
  mlFullEstoque: 1024 * 1024,
  // Ate 31 dias x 2 modos x 5 secoes x `max_linhas` (a tool manda no maximo 100; padrao 20).
  roboAnuncios: 2 * 1024 * 1024,
};

/** Unicos parametros que a fonte le como lista (`list[str] = Query`). */
const LIST_PARAMS = new Set(["brands", "classificacoes"]);

/** Unico segmento dinamico de caminho aceito: o mes das metas. */
const MES_VALIDO = /^\d{4}-(0[1-9]|1[0-2])$/;

function allowedParamsFor(endpoint: EndpointKey): ReadonlySet<string> {
  return OPERATIONAL_PARAMS[endpoint] ?? ALLOWED_PARAMS;
}

/**
 * Lista vira parametro REPETIDO (`?brands=a&brands=b`), que e' como o FastAPI
 * le `list[str] = Query(...)`. As rotas que esperam CSV recebem string pronta.
 */
export type QueryParams = Record<
  string,
  string | number | boolean | readonly string[] | undefined
>;

export type TorreClientOptions = {
  baseUrl: string;
  /** Chave de servico; enviada em `x-torre-service-key`. Vazia = ausente. */
  serviceKey?: string | undefined;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  maxBytes?: number;
};

const DEFAULT_TIMEOUT_MS = 8_000;
const DEFAULT_MAX_BYTES = 256 * 1024;

const encoder = new TextEncoder();

/** Tamanho em BYTES UTF-8 — nao em caracteres. */
function utf8Bytes(s: string): number {
  return encoder.encode(s).byteLength;
}

function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === "AbortError";
}

function abortError(): Error {
  const e = new Error("aborted");
  e.name = "AbortError";
  return e;
}

export class TorreClient {
  private readonly baseUrl: string;
  private readonly fetchImpl: typeof fetch;
  private readonly timeoutMs: number;
  /** true = o chamador fixou o timeout; entao nenhum override por endpoint vale. */
  private readonly timeoutFixed: boolean;
  private readonly maxBytes: number;
  private readonly serviceKey: string | undefined;

  constructor(opts: TorreClientOptions) {
    // Validacao estrita e unica da base: https, sem credencial, sem query,
    // sem fragment e sem path. Um path configurado aqui seria ignorado adiante,
    // entao recusamos em vez de descartar em silencio.
    if (!isUsableBackendUrl(opts.baseUrl)) {
      throw toolError("MISSING_CONFIGURATION");
    }
    this.baseUrl = new URL(opts.baseUrl).origin;
    this.fetchImpl = opts.fetchImpl ?? fetch;
    this.timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.timeoutFixed = opts.timeoutMs !== undefined;
    this.maxBytes = opts.maxBytes ?? DEFAULT_MAX_BYTES;
    this.serviceKey = opts.serviceKey?.trim() || undefined;
  }

  /**
   * GET em um endpoint allowlisted. Devolve JSON parseado; a validacao do
   * contrato de negocio e' responsabilidade da tool (ver `upstream.ts`).
   *
   * O timeout cobre TODA a operacao — nao apenas os headers.
   */
  async get(endpoint: EndpointKey, params: QueryParams = {}): Promise<unknown> {
    const path = ENDPOINTS[endpoint];
    if (!path) throw toolError("MISSING_CONFIGURATION");

    // `{mes}` so' e' preenchido com `AAAA-MM` valido; qualquer outra coisa (inclusive
    // `../`) falha ANTES do fetch. O parametro nao vai para a query string.
    let caminho: string = path;
    if (path.includes("{mes}")) {
      const mes = params.mes;
      if (typeof mes !== "string" || !MES_VALIDO.test(mes)) throw toolError("MISSING_CONFIGURATION");
      caminho = path.replace("{mes}", mes);
    }
    const url = new URL(this.baseUrl + caminho);
    for (const [k, v] of Object.entries(params)) {
      // A allowlist e' checada ANTES do descarte de `undefined`: um typo cujo
      // valor por acaso seja `undefined` tambem precisa falhar, senao o erro
      // fica latente ate o dia em que aquele parametro passa a ter valor.
      if (!allowedParamsFor(endpoint).has(k)) {
        // Falha ANTES do fetch: zero chamada upstream.
        throw toolError("MISSING_CONFIGURATION");
      }
      if (v === undefined || (k === "mes" && endpoint === "metas")) continue;
      // Lista em parametro escalar e' recusada: o FastAPI le o ULTIMO valor e
      // a guarda abaixo o primeiro — os dois nunca podem discordar.
      if (Array.isArray(v) && (!LIST_PARAMS.has(k) || CSV_ONLY_ENDPOINTS.has(endpoint))) {
        throw toolError("MISSING_CONFIGURATION");
      }
      if (Array.isArray(v)) {
        for (const item of v) url.searchParams.append(k, String(item));
      } else {
        url.searchParams.set(k, String(v));
      }
    }

    // A fila da Expedicao e' por pedido. Nenhuma tool pode pedi-la: a trava
    // fica no adapter, e nao so' na tool, para que um descuido futuro em
    // qualquer chamada falhe fechado em vez de devolver linha de pedido.
    const fila = url.searchParams.getAll("include_queue");
    if (endpoint === "expedicao" && (fila.length !== 1 || fila[0] !== "false")) {
      throw toolError("MISSING_CONFIGURATION");
    }

    const maxBytes = ENDPOINT_MAX_BYTES[endpoint] ?? this.maxBytes;
    const controller = new AbortController();
    const timeoutMs = this.timeoutFixed ? this.timeoutMs : (ENDPOINT_TIMEOUT_MS[endpoint] ?? this.timeoutMs);
    const timer = setTimeout(() => controller.abort(), timeoutMs);

    try {
      let res: Response;
      try {
        res = await this.fetchImpl(url.toString(), {
          method: "GET",
          signal: controller.signal,
          headers: this.serviceKey
            ? { accept: "application/json", "x-torre-service-key": this.serviceKey }
            : { accept: "application/json" },
          // Sem cookie de usuario: a identidade e' a chave de servico (se houver),
          // que nunca e' propagada a erro, log ou resposta ao modelo.
          cache: "no-store",
        });
      } catch (err) {
        // Nem a URL nem a mensagem original sao propagadas.
        throw toolError(
          isAbortError(err) || controller.signal.aborted ? "SOURCE_TIMEOUT" : "SOURCE_UNAVAILABLE",
        );
      }

      if (!res.ok) {
        // 4xx/5xx do backend OU pagina HTML do WAF: em nenhum caso o corpo e'
        // lido para o modelo, e o status nao e' exposto.
        throw toolError("SOURCE_UNAVAILABLE");
      }

      // Content-Type precisa ser JSON. Um 200 com HTML e' resposta invalida.
      const contentType = res.headers.get("content-type") ?? "";
      if (!contentType.toLowerCase().includes("application/json")) {
        throw toolError("INVALID_UPSTREAM_RESPONSE");
      }

      const declared = Number(res.headers.get("content-length") ?? "");
      if (Number.isFinite(declared) && declared > maxBytes) {
        throw toolError("INVALID_UPSTREAM_RESPONSE");
      }

      // A leitura do corpo continua sob o MESMO deadline.
      const body = await this.readCapped(res, controller.signal, maxBytes);

      try {
        return JSON.parse(body) as unknown;
      } catch {
        throw toolError("INVALID_UPSTREAM_RESPONSE");
      }
    } finally {
      // Limpo exatamente uma vez, ao final da operacao COMPLETA (resposta,
      // corpo e parse) — nao logo apos os headers.
      clearTimeout(timer);
    }
  }

  /**
   * Le o corpo respeitando o teto em bytes E o deadline. Um corpo que fica
   * pendurado apos os headers termina como `SOURCE_TIMEOUT`, nao pendura a
   * invocacao.
   */
  private async readCapped(res: Response, signal: AbortSignal, maxBytes: number): Promise<string> {
    const reader = res.body?.getReader();

    if (!reader) {
      // Fallback sem stream: ainda assim sob o deadline, e medindo BYTES.
      let text: string;
      try {
        text = await this.withDeadline(res.text(), signal);
      } catch (err) {
        throw toolError(
          isAbortError(err) || signal.aborted ? "SOURCE_TIMEOUT" : "INVALID_UPSTREAM_RESPONSE",
        );
      }
      if (utf8Bytes(text) > maxBytes) throw toolError("INVALID_UPSTREAM_RESPONSE");
      return text;
    }

    const decoder = new TextDecoder();
    let total = 0;
    let out = "";

    try {
      for (;;) {
        const chunk = await this.withDeadline(reader.read(), signal);
        if (chunk.done) break;
        total += chunk.value?.byteLength ?? 0;
        if (total > maxBytes) throw toolError("INVALID_UPSTREAM_RESPONSE");
        out += decoder.decode(chunk.value, { stream: true });
      }
    } catch (err) {
      if (isAbortError(err) || signal.aborted) throw toolError("SOURCE_TIMEOUT");
      throw err;
    } finally {
      // Libera a conexao mesmo em erro/abort — mas SEM aguardar.
      //
      // `cancel()` de um stream/adaptador hostil pode nunca resolver; se
      // esperassemos por ele aqui, a tool ficaria pendurada DEPOIS de o
      // deadline ja ter expirado — anulando o proprio timeout. O cancelamento
      // e' best-effort e nao participa do deadline.
      void reader.cancel().catch(() => {
        /* best-effort: o objetivo e' apenas nao vazar o stream */
      });
    }

    out += decoder.decode();
    return out;
  }

  /**
   * Corre a promessa contra o abort do deadline. Sem isso, um corpo pendente
   * ficaria esperando indefinidamente mesmo com o timer disparado.
   */
  private withDeadline<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
    if (signal.aborted) return Promise.reject(abortError());

    let onAbort: (() => void) | undefined;
    const aborted = new Promise<never>((_resolve, reject) => {
      onAbort = () => reject(abortError());
      signal.addEventListener("abort", onAbort, { once: true });
    });
    // Evita "unhandled rejection" se o abort disparar depois do fim da leitura.
    aborted.catch(() => {});

    return Promise.race([promise, aborted]).finally(() => {
      if (onAbort) signal.removeEventListener("abort", onAbort);
    }) as Promise<T>;
  }
}

// ---------------------------------------------------------------------------
// Helpers de leitura do payload ja validado
// ---------------------------------------------------------------------------

/**
 * Numero ou `null`. Preserva zero e preserva ausencia: o que nao e' numero
 * finito vira `null`, JAMAIS 0.
 */
export function numOrNull(v: unknown): number | null {
  if (typeof v === "number" && Number.isFinite(v)) return v;
  return null;
}

const DECIMAL_TEXT = /^-?\d+(\.\d+)?$/;

/**
 * Dinheiro/medida que o FastAPI serializa como `Decimal` chega como STRING
 * (`"4049397.15"`). Numero finito ou texto decimal estrito viram numero; o
 * resto (null, "", "NaN", "1e9") vira `null` — JAMAIS 0.
 */
export function decOrNull(v: unknown): number | null {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v === "string" && DECIMAL_TEXT.test(v)) {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

/** Inteiro ou `null`, com a mesma regra de preservacao. */
export function intOrNull(v: unknown): number | null {
  const n = numOrNull(v);
  return n === null ? null : Math.trunc(n);
}

export function strOrNull(v: unknown): string | null {
  return typeof v === "string" && v.length > 0 ? v : null;
}
