import { useEffect, useMemo, useState } from "react";
import type { Repo } from "../contracts";
import {
  captureProject,
  MAX_SELECTION,
  refreshProjects,
  restoreProjects,
  SELECTION_KEY,
  toggleProject,
} from "./selectionContext";

export function useProjectSelection(
  repos: Repo[],
  query: string,
  atlasId: string | null,
  storageKey = SELECTION_KEY,
  initialIds?: string[],
  locked = false,
) {
  const [projects, setProjects] = useState(() => {
    if (initialIds) return initialIds.flatMap(id => {
      const repo = repos.find(r => r.id === id);
      return repo ? [captureProject(repo, query, atlasId)] : [];
    }).slice(0, MAX_SELECTION);
    try {
      return restoreProjects(localStorage.getItem(storageKey));
    } catch {
      return [];
    }
  });
  const [selecting, setSelecting] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    setProjects((old) => refreshProjects(old, repos, atlasId));
  }, [repos, atlasId]);
  useEffect(() => {
    try {
      localStorage.setItem(
        storageKey,
        JSON.stringify({ schema_version: "selection-draft.v1", projects }),
      );
      setError("");
    } catch {
      setError("本地保存失败，选集仅在本次页面中保留。");
    }
  }, [projects, storageKey]);
  const ids = useMemo(
    () => new Set(projects.map((item) => item.repo.id)),
    [projects],
  );
  return {
    projects,
    ids,
    selecting,
    setSelecting,
    error,
    full: projects.length >= MAX_SELECTION,
    locked,
    restoreScope(names: string[], source: Repo[] = repos) {
      const targets = names.map(name => source.find(repo => repo.name.toLowerCase() === name.toLowerCase()));
      if (!targets.length || targets.length > MAX_SELECTION || targets.some(repo => !repo)) return;
      setProjects(old => old.length === targets.length && old.every((project, i) => project.repo.id === targets[i]!.id)
        ? old : targets.map(repo => captureProject(repo!, query, atlasId)));
    },
    toggle(repo: Repo) {
      if (locked) return;
      const onMap = repos.some((item) => item.id === repo.id);
      setProjects((old) =>
        toggleProject(
          old,
          captureProject(repo, onMap ? query : null, onMap ? atlasId : null),
        ),
      );
    },
    remove(id: string) {
      if (locked) return;
      setProjects((old) => old.filter((item) => item.repo.id !== id));
    },
    clear() {
      if (locked) return;
      setProjects([]);
    },
  };
}
