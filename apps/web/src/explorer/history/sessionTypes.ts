import type { Atlas, Result } from "../api";
import type { DeepDive } from "../contracts";

export type ChatMessage = { id?: string; run_id?: string; role: "user" | "assistant"; content: string;
  resumeId?: string; continued?: boolean; stars?: string };
export type AgentRun = { id: string; session_id?: string; session_revision?: number; status: string;
  branch_id?: string; base_state_id?: string; exploration?: ExplorationPosition;
  mode?: "chat" | "deep_dive"; budget_unit?: "steps" | "model_calls"; deep_dive?: DeepDive;
  metrics?: { version: number; model: ModelCounts; by_source: { agent: ModelCounts; analysis: ModelCounts };
    projects: { candidates: number; displayed: number; with_materials: number }; partial: boolean } | null;
  stop_reason?: string;
  events: string[]; graph: Result | null; atlas: Atlas | null; answer: string; error: string;
  can_continue?: boolean; budget?: { used: number; limit: number } };
export type ModelCounts = { requests: number; attempts: number; retries: number };
export type SessionUI = { draft: string; starChoice: string; viewMode: "graph" | "list";
  showTopics: boolean; showLinks: boolean; topic: string; panel: "projects" | "routes"; routeId: string; selected_ids: string[] };
export const DEFAULT_SESSION_UI: SessionUI = { draft: "", starChoice: "auto", viewMode: "graph",
  showTopics: false, showLinks: true, topic: "", panel: "projects", routeId: "", selected_ids: [] };
export type SessionView = { graph: Result | null; atlas: Atlas | null; ui: SessionUI };
export type SessionSummary = { id: string; title: string; revision: number; updated_at: string };
export type ExplorerSession = SessionSummary & { messages: ChatMessage[]; view: SessionView;
  exploration?: ExplorationPosition;
  head_run_id: string | null; latest_run: AgentRun | null };

export type ExplorationPosition = { branch_id: string; branch_title: string; state_id: string;
  head_state_id: string; origin: string; at_head: boolean; kind?: "explore" | "research" | "archive";
  scope?: string[]; home_branch_id?: string; background_messages?: number };
export type ExplorationBranch = { id: string; title: string; source_state_id: string | null;
  head_state_id: string; origin: string; created_at: string; kind?: string; scope?: string[] };
export type StatePreview = { state_id: string; label: string; branch_id: string; messages: ChatMessage[]; view: SessionView };
export type ExplorationNode = { id: string; branch_id: string; parent_id: string | null; label: string;
  origin: string; created_at: string; run_id: string | null; graph_version_id: number | null; projects: number };
export type ExplorationTree = ExplorationPosition & { branches: ExplorationBranch[]; states: ExplorationNode[]; path: string[] };
