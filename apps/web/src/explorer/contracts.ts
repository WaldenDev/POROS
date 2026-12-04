import type { SearchFilters } from "./searchFilters";

export type ExpansionMode = "alternatives" | "ecosystem" | "inspiration";
export const expansionModes: Record<ExpansionMode, string> = {
  alternatives: "同类替代",
  ecosystem: "配套生态",
  inspiration: "灵感延伸",
};
export type Relation = {
  source_id: string;
  source_name: string;
  mode: ExpansionMode;
  basis: "documented_reference" | "inference";
  provider: string;
  reason: string;
  evidence: { kind: string; url: string; excerpt: string }[];
};
export type Repo = {
  id: string;
  name: string;
  url: string;
  description: string;
  stars: number;
  language: string;
  topics: string[];
  avatar: string;
  reason?: string;
  license?: string;
  open_issues?: number;
  relations?: Relation[];
  understanding?: Understanding;
  baseline_dossier_id?: string;
  baseline_version?: string;
  baseline_summary?: { role: Understanding["role"]; purpose: string };
  baseline_backfill?: { status: string; reason: string; message: string };
};
export type Edge = {
  source: string;
  target: string;
  kind: string;
  evidence_url?: string;
  mode?: ExpansionMode;
  basis?: Relation["basis"];
  knowledge?: KnowledgeRelation;
};
export type Fact = {
  id: string;
  repo_id: string;
  kind: "purpose" | "mechanism" | "interface" | "boundary";
  claim: string;
  citation: {
    document_id: string;
    url: string;
    excerpt: string;
    kind: string;
    path?: string;
    commit?: string;
    snapshot_hash: string;
    start_line: number;
    end_line: number;
    document_version_id?: string;
    content_hash?: string;
  };
};
export type Understanding = {
  repo_id: string;
  name: string;
  role: "application" | "library" | "infrastructure" | "resource" | "example";
  facts: Fact[];
  unknowns: string[];
  snapshot_hash: string;
  fetched_at: string;
};
export type DossierView = {
  status: "ready" | "legacy";
  dossier: null | { id: string; kind: "baseline"; model: string; prompt_version: string; created_at: string;
    understanding: Understanding; reading?: { complete: boolean; characters: number; ranges: number[][] } };
  documents: { id: string; path: string; kind: string; url: string; commit_sha: string; completeness: string;
    range: number[]; sections: { title: string; start_line: number; end_line: number }[] }[];
};
export type DocumentPage = { id: string; path: string; url: string; range: number[]; total_range: number[];
  lines: { number: number; text: string }[] };
export type KnowledgeRelation = {
  id: string;
  source: string;
  target: string;
  kind: "same_problem" | "complements" | "integrates" | "references";
  claim: string;
  distinction: string;
  design_question?: string;
  significance?: string;
  basis: "documented" | "inference";
  fact_ids: string[];
  pending_checks?: string[];
  review?: { method: "model" | "document_link"; reason: string };
};
export type LandscapeRoute = {
  id: string;
  title: string;
  description: string;
  members: { repo_id: string; reason: string; fact_ids: string[] }[];
};
export type RelationDecision = {
  relation_id: string;
  source: string;
  target: string;
  kind: KnowledgeRelation["kind"];
  verdict: "retain" | "omit" | "reference_only" | "pending";
  reason: string;
  fact_ids: string[];
  replacement_id?: string;
};
export type Atlas = {
  id: string;
  status: "complete" | "partial";
  model: string;
  created_at: string;
  checked_at: string;
  deep_dive?: DeepDive;
  understandings: Understanding[];
  relations: KnowledgeRelation[];
  curation_status?: "pending" | "complete" | "partial" | "failed" | "blocked";
  coverage?: { total: number; analyzed: number; missing: string[] };
  relation_decisions?: RelationDecision[];
  landscape?: {
    summary: string;
    routes: LandscapeRoute[];
    unassigned_repo_ids: string[];
    scope_note: string;
  };
  warnings: string[];
  metrics: {
    repositories: number;
    facts: number;
    relations: number;
    model_calls: number;
    cached_repositories: number;
    map_cache_hit: boolean;
    elapsed_seconds: number;
  };
};
export type DeepDive = {
  status: "complete" | "partial";
  completion_basis?: "selected_findings" | "all_pairs" | null;
  summary?: string;
  open_questions?: string[];
  examined_pairs?: number;
  reused_facts?: number | null;
  scope: string[];
  pairs: { source: string; target: string; status: "supported" | "insufficient" | "unexamined" | "failed"; reason: string }[];
  files_read: number;
  model_attempts: number;
  model_attempt_limit?: number;
  cached?: boolean;
};
export const relationKinds = {
  same_problem: "相同问题",
  complements: "潜在互补",
  integrates: "文档声明集成",
  references: "文档引用",
};
export const roles = {
  application: "应用",
  library: "开发库",
  infrastructure: "基础设施",
  resource: "资料清单",
  example: "示例 / 教程",
};
export type Result = {
  candidates?: Repo[];
  candidate_edges?: Edge[];
  admission?: { version: number; accepted: number; total: number; retained_previous?: boolean;
    model_calls?: number; states: { id: string; name: string; status: string; reason: string; message?: string }[] };
  query?: string;
  filters?: SearchFilters;
  repos: Repo[];
  warnings: string[];
  edges: Edge[];
  analysis_available?: boolean;
  atlas?: Atlas;
  expansion?: {
    source_id: string;
    mode: ExpansionMode;
    provider: string;
    judgment_provider: string;
    strategy: string;
    candidate_count: number;
    accepted_count: number;
    new_repo_count?: number;
    existing_repo_count?: number;
  };
};
