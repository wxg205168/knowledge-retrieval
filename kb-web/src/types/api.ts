// 后端接口 DTO 类型

export interface ApiResult<T> {
  request_id: string
  status: number // 1 (plugin) 或 200 (api/v1) 表示成功
  message: string
  data: T
}

export interface DomainFile {
  doc_id: string
  file_name: string
}

// 领域元数据：/api/v1/knowledge/domains 返回项
// code = 集合前缀（传给检索/入库//answer 的 domains/domain 仍用 code），name = 中文显示名，desc = 领域描述（可空）
export interface DomainMeta {
  code: string
  name: string
  desc: string
}

export interface DomainStat {
  domain: string
  file_count: number
  chunk_count: number
  today_new: number
  tagged_files: number
}

export interface DuplicateFile {
  file_name: string
  domains: string[]
  count: number
}

export interface RawStoreDomainStat {
  domain: string
  file_count: number
  total_bytes: number
}

export interface RawStoreStats {
  enabled: boolean
  total_files?: number
  total_bytes?: number
  today_new?: number
  by_domain?: RawStoreDomainStat[]
  error?: string
}

export interface RawFileItem {
  domain: string
  doc_id: string
  filename: string
  mime: string
  size: number
  enc_size: number
  algo: string
  created_at: string
  knowledge_type?: string
}

export interface RawListData {
  enabled: boolean
  items?: RawFileItem[]
  error?: string
}

export interface RawDeleteResult {
  domain: string
  doc_id: string
  es: { chunk_deleted?: number; segment_deleted?: number; qa_deleted?: number; error?: string }
  raw: { raw_deleted: boolean; decremented: boolean; meta?: unknown; error?: string }
}

export interface StatsData {
  total_files: number
  total_chunks: number
  total_domains: number
  today_new_files: number
  domains: DomainStat[]
  duplicate_files: DuplicateFile[]
  governance: {
    duplicate_count: number
    anomaly_count: number
    queued_files: number
    processing_files: number
  }
  ai_analysis: {
    dup_detection_done_pct: number
    today_scanned: number
    auto_tagged: number
  }
  raw_store?: RawStoreStats
}

export interface SimilarMatch {
  domain: string
  file_name: string
  doc_id: string
  score: number
  matched_content: string[]
  reason: string
}

export interface SimilarData {
  mode: 'filename' | 'content'
  matches: SimilarMatch[]
  by_domain: Record<string, SimilarMatch[]>
  total: number
}

export interface SearchItem {
  id: string
  collection: string
  score: number
  content: string
  summary: string | null
  metadata: { filename?: string; file_name?: string; [k: string]: unknown }
  combined_scores?: { first_score: number; second_score: number; combined_score: number }
}

export interface DirectSearchResponse {
  query: string
  mode: 'direct' | 'hybrid'
  domain: string
  level: 'chunk' | 'segment' | 'qa'
  elapsed_ms: number
  results: SearchItem[]
  // 仅 hybrid（向量+ES RRF）返回：检索链路 trace，结构见 HybridTrace
  trace?: HybridTrace | null
}

// Hybrid（向量+ES RRF）检索链路 trace，内联随响应返回（无需 trace_id 回拉）
export interface HybridTraceStage {
  vector_ms: number
  es_ms: number
  fuse_ms: number
}

export interface HybridTraceChannel {
  count: number
  top_k: number
  threshold?: number | null
  titles: string[]
}

export interface HybridFusedItem {
  id: string
  title: string
  score: number
  channels: ('vector' | 'es')[]
}

export interface HybridTrace {
  mode: 'hybrid'
  query: string
  domain: string
  level: string
  elapsed_ms: number
  stages: HybridTraceStage
  vector: HybridTraceChannel
  es: HybridTraceChannel
  fused: {
    algorithm: string
    k: number
    before_dedup: number
    unique_count: number
    final_count: number
    items: HybridFusedItem[]
  }
}

export interface SmallToBigSearchResponse {
  query: string
  mode: 'small_to_big'
  domain: string
  elapsed_ms: number
  chunk_results: SearchItem[]
  segment_results: SearchItem[]
  qa_results: SearchItem[]
}

export interface AgenticSearchResponse {
  mode: 'agentic'
  elapsed_ms: number
  results: SearchItem[]
  trace_id: string
}

// Agentic RAG 链路 trace（POST /plugin/rag/trace 取回）
export interface RetrievalPlan {
  mode: 'vector' | 'keyword' | 'hybrid'
  vector_enable: boolean
  keyword_enable: boolean
  vector_topk: number
  keyword_topk: number
  reasoning: string
  source: 'rule' | 'llm' | 'cache' | 'default'
  ms?: number
}

export interface RagTraceRewrite {
  alts: string[]
  ok: boolean
  ms?: number
}

export interface RagTraceRound {
  attempt: number
  queries: string[]
  candidates: number
  vector_count?: number
  keyword_count?: number
  merged_count?: number
  recall_titles?: string[]
  kept: number
  kept_items?: { title: string; content: string }[]
  dropped?: { title: string; content: string }[]
  sufficient: boolean
  need_retry: boolean
  rewrite?: RagTraceRewrite
  stages?: { retrieve_ms?: number; evaluate_ms?: number }
  plan: RetrievalPlan
}

export interface RagTrace {
  query: string
  plan_history: RetrievalPlan[]
  rounds: RagTraceRound[]
  final_count: number
  elapsed_ms: number
  stages?: {
    plan_ms?: number
    retrieve_ms?: number
    evaluate_ms?: number
    rewrite_ms?: number
    assemble_ms?: number
  }
}

export type SearchResponse = DirectSearchResponse | SmallToBigSearchResponse | AgenticSearchResponse

export interface TicketStatus {
  ticket: string
  request_id: string
  status: 'not_started' | 'running' | 'finished' | 'interrupted' | string
  message: string
  total_files: number
  processed_files: number
  success_files: number
  failed_files: number
  replaced_files?: number
  skipped_files?: number
  start_at: string
  end_at: string
  updated_at: string
}

export interface IngestFile {
  domain: string
  tags: string
  file_name: string
  content: string // base64
  is_base64: string // 'true'
  notify_file_id?: string
  knowledge_type: string // 必填：RULE/TESTCASE/API/MAPPING/QA，人工指定
}

export interface IngestAddResponse {
  ticket: string
}

export interface IngestLogLine {
  ts: string
  level: string
  logger: string
  msg: string
}

// 智能问答（RAG Generation）—— 证据可溯的流式回答
export interface TcField {
  label: string
  value: string
}

export interface AnswerCitation {
  n: number // 全局引用号 [1]..[n]
  domain: string
  filename: string
  chunk_id: string
  content: string
  score: number
  source_type?: string
  chapter_path?: string
  tc_fields?: TcField[]
}

export interface AnswerStart {
  session_id: string // 为空表示 no_evidence
  citations: AnswerCitation[]
  trace_ids: string[] // 各域 trace_id（形如 "sse::xxxx"）；retrieving 态立即返回，前端可凭此轮询链路
  status: 'retrieving' | 'generating' | 'no_evidence' | string
  retrieval_ms?: number | null
}

export interface AnswerChunk {
  ts: string
  text: string
  done: boolean
  final?: AnswerFinal | null
  // 结构化事件（逐轮实时检索链路 / 证据下发 / 无证据）。缺省=token 片段（向后兼容）
  event?: 'token' | 'trace' | 'citations' | 'final' | 'no_evidence'
  domain?: string        // event='trace' 时：该域 domain code
  trace?: RagTrace        // event='trace' 时：该域当前 trace 快照
  citations?: AnswerCitation[]  // event='citations' 时：检索完成的证据列表
}

export interface AnswerFinal {
  answer_full: string
  audit: {
    unsupported_count: number
    unsupported_sentences: string[]
    cited_indices: number[]
    out_of_range_indices?: number[]
    valid_count?: number
    error?: string
  }
  generation_ms?: number
  error?: string | null
}

export interface AnswerStream {
  chunks: AnswerChunk[]
  next_offset: number
  finished: boolean
  final?: AnswerFinal | null
  error?: string
}

export interface AnswerTrace {
  session_id: string
  query: string
  trace_ids: string[]
  retrieval_ms: number
  generation: {
    answer_full: string
    citations_count: number
    audit: AnswerFinal['audit']
    generation_ms?: number
    error?: string | null
    total_ms?: number
  }
  elapsed_ms: number
}

// 大模型直答（不检索知识库）：发起后返回独立 session_id，流式拉取复用 AnswerStream
export interface DirectAnswerStart {
  session_id: string
  status: 'generating' | string
}