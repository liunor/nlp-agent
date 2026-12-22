import { fileSpaceViewUrl } from "@/shared/utils/file-reference";
import { useCallback, type Dispatch, type MutableRefObject, type SetStateAction } from "react";

import { api } from "@/platform/http/api";
import {
  extractConcepts,
  stripLearningContext,
} from "@/platform/storage/learning-preferences";
import { StudentSocket } from "@/platform/realtime/client";
import type { ChatMessage, LearningPreferences, SessionLearningMeta, TurnRecord } from "@/shared/types";
import { readRejectedDrafts } from "./rejected-drafts";

function restoredAttachments(turn: TurnRecord): ChatMessage["attachments"] {
  const attachments: NonNullable<ChatMessage["attachments"]> = [];
  for (const file of turn.file_refs ?? []) {
    attachments.push({ fileId: file.id, expectedHash: file.sha256, fileName: file.name,
      displayName: file.name, mediaType: file.mime_type ?? "application/octet-stream", workspaceId: file.workspace_id,
      url: fileSpaceViewUrl(file.id, file.workspace_id, file.sha256), width: 0, height: 0, status: "ready" });
  }
  for (const match of turn.file_refs?.length ? [] : turn.input_text.matchAll(/^\[文件\] (.+)$/gm)) {
    try {
      const file = JSON.parse(match[1]);
      if (typeof file.id !== "string" || typeof file.name !== "string") continue;
      attachments.push({ fileId: file.id, expectedHash: file.sha256, fileName: file.name,
        displayName: file.name, mediaType: file.mime_type ?? "application/octet-stream",
        workspaceId: file.workspace_id,
        url: fileSpaceViewUrl(file.id, file.workspace_id, file.sha256), width: 0, height: 0, status: "ready" });
    } catch { /* An incomplete legacy record does not invalidate the conversation. */ }
  }
  for (const match of turn.input_text.matchAll(/^\[图片\]\s+([^\r\n]+)$/gm)) {
    const fileName = match[1].trim();
    if (!fileName || fileName.includes("/") || fileName.includes("\\") || fileName.includes("..")) continue;
    attachments.push({
      fileName,
      url: `/api/v1/uploads/${encodeURIComponent(turn.session_id)}/${encodeURIComponent(fileName)}`,
      mediaType: "",
      width: 0,
      height: 0,
      status: "ready" as const,
    });
  }
  return attachments.length ? attachments : undefined;
}

export function turnMessages(turn: TurnRecord): ChatMessage[] {
  const createdAt = turn.created_at;
  const result: ChatMessage[] = [{
    id: `${turn.turn_id}:user`,
    turnId: turn.turn_id,
    role: "user",
    content: stripLearningContext(turn.input_text),
    attachments: restoredAttachments(turn),
    createdAt,
  }];
  result.push({
    id: `${turn.turn_id}:assistant`,
    turnId: turn.turn_id,
    role: "assistant",
    content: turn.final_text ?? "",
    status: turn.status,
    createdAt: turn.started_at ?? createdAt,
    startedAt: turn.started_at ?? undefined,
    completedAt: turn.completed_at ?? undefined,
    queuePosition: turn.queue_position ?? undefined,
    queueWaitedS: turn.waited_s ?? undefined,
    queueObservedAt: turn.status === "accepted" ? new Date().toISOString() : undefined,
  });
  return result;
}

interface TurnHistoryOptions {
  activeSessionRef: MutableRefObject<string | null>;
  socketRef: MutableRefObject<StudentSocket | null>;
  preferencesRef: MutableRefObject<LearningPreferences>;
  inFlightTurnIds: MutableRefObject<Set<string>>;
  loadGenerationRef: MutableRefObject<number>;
  draftOwner?: string | null;
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
  setLoadingMessages: Dispatch<SetStateAction<boolean>>;
  updateSessionMeta: (sessionId: string, patch: Partial<SessionLearningMeta>) => void;
}

export function useTurnHistory({
  activeSessionRef,
  socketRef,
  preferencesRef,
  inFlightTurnIds,
  loadGenerationRef,
  draftOwner = null,
  setMessages,
  setLoadingMessages,
  updateSessionMeta,
}: TurnHistoryOptions) {
  return useCallback(async (sessionId: string) => {
    const generation = ++loadGenerationRef.current;
    setLoadingMessages(true);
    try {
      const response = await api.listTurns(sessionId);
      if (generation !== loadGenerationRef.current || activeSessionRef.current !== sessionId) return;
      const turns = [...response.items].reverse();
      const restored = turns.flatMap(turnMessages);
      const restoredTurnIds = new Set(turns.map((turn) => turn.turn_id));
      const failedDrafts = readRejectedDrafts(draftOwner, sessionId);
      for (const turnId of restoredTurnIds) inFlightTurnIds.current.delete(turnId);
      setMessages((current) => {
        // History may have been read just before a stop or final frame.
        // An older active status must not put a settled reply back in flight.
        const settled = new Map(current.filter((m) => m.role === "assistant"
          && m.status && !["running", "accepted"].includes(m.status)).map((m) => [m.turnId, m]));
        return [
          ...restored.map((m) => m.role === "assistant" && (m.status === "running" || m.status === "accepted")
            ? settled.get(m.turnId) ?? m : m),
          ...failedDrafts,
          ...current.filter((message) => inFlightTurnIds.current.has(message.turnId) && !restoredTurnIds.has(message.turnId)
            && !failedDrafts.some((draft) => draft.id === message.id)),
        ];
      });
      const first = turns[0];
      const lastAnswer = [...turns].reverse().find((turn) => turn.final_text)?.final_text;
      if (first) {
        const stored = preferencesRef.current.sessions[sessionId];
        updateSessionMeta(sessionId, {
          summary: lastAnswer?.replace(/[#*_`]/g, "").slice(0, 180),
          concepts: lastAnswer ? extractConcepts(lastAnswer) : stored?.concepts,
        });
      }
      for (const turn of turns) {
        if (["accepted", "running"].includes(turn.status)) socketRef.current?.resume(turn.turn_id, 0);
      }
    } finally {
      if (generation === loadGenerationRef.current) setLoadingMessages(false);
    }
  }, [activeSessionRef, draftOwner, inFlightTurnIds, loadGenerationRef, preferencesRef, setLoadingMessages, setMessages, socketRef, updateSessionMeta]);
}
