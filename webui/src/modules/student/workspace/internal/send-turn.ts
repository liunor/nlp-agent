import { useCallback, type Dispatch, type MutableRefObject, type SetStateAction } from "react";

import { api } from "@/platform/http/api";
import { StudentSocket } from "@/platform/realtime/client";
import type { ChatAttachment, ChatMessage, KnowledgeBookContext, LearningPreferences, RealtimeRequestError, SessionLearningMeta, UserSettings } from "@/shared/types";
import { createUuid } from "@/shared/utils/uuid";

const CANCEL_FALLBACK_SETTLE_MS = 2_000;

interface TurnSenderOptions {
  activeSessionRef: MutableRefObject<string | null>;
  socketRef: MutableRefObject<StudentSocket | null>;
  pendingRequests: MutableRefObject<Map<string, string>>;
  pendingDrafts: MutableRefObject<Map<string, { sessionId: string; owner: string | null; message: ChatMessage }>>;
  draftOwner?: string | null;
  inFlightTurnIds: MutableRefObject<Set<string>>;
  cancelledTurnIds: MutableRefObject<Set<string>>;
  preferences: LearningPreferences;
  settings: UserSettings;
  canSend?: () => boolean;
  thinkingSupported?: boolean;
  messages: ChatMessage[];
  createBackendSession: () => Promise<string | null>;
  updateSessionMeta: (sessionId: string, patch: Partial<SessionLearningMeta>) => void;
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
  setRequestError: Dispatch<SetStateAction<RealtimeRequestError | null>>;
}

export function useTurnSender({
  activeSessionRef,
  socketRef,
  pendingRequests,
  pendingDrafts,
  draftOwner = null,
  inFlightTurnIds,
  cancelledTurnIds,
  preferences,
  settings,
  messages,
  createBackendSession,
  updateSessionMeta,
  setMessages,
  setRequestError,
  canSend = () => true,
  thinkingSupported = true,
}: TurnSenderOptions) {
  const send = useCallback(async (content: string, attachments?: ChatAttachment[], knowledgeBookContext?: KnowledgeBookContext) => {
    if (!canSend()) return;
    setRequestError(null);
    const requestId = createUuid();
    const optimisticId = `${requestId}:user`;
    const optimisticAssistantId = `${requestId}:assistant`;
    inFlightTurnIds.current.add(requestId);
    pendingRequests.current.set(requestId, optimisticId);

    const optimisticMessage: ChatMessage = {
      id: optimisticId,
      turnId: requestId,
      role: "user",
      content: content.trim(),
      ...(attachments?.length ? { attachments: attachments.map((attachment) => ({
        fileName: attachment.fileName,
        fileId: attachment.fileId,
        expectedHash: attachment.expectedHash,
        workspaceId: attachment.workspaceId,
        displayName: attachment.displayName,
        url: attachment.url,
        mediaType: attachment.mediaType,
        width: attachment.width,
        height: attachment.height,
        status: "ready" as const,
      })) } : {}),
      createdAt: new Date().toISOString(),
    };

    const optimisticAssistantMessage: ChatMessage = {
      id: optimisticAssistantId,
      turnId: requestId,
      clientRequestId: requestId,
      role: "assistant",
      content: "",
      status: "accepted",
      activities: [],
      createdAt: new Date().toISOString(),
    };
    setMessages((current) => [...current, optimisticMessage, optimisticAssistantMessage]);

    let sessionId = activeSessionRef.current;
    if (!sessionId) {
      try {
        sessionId = await createBackendSession();
      } catch {
        inFlightTurnIds.current.delete(requestId);
        if (pendingRequests.current.delete(requestId)) {
          setMessages((current) => current
            .filter((m) => m.id !== optimisticAssistantId)
            .map((m) => m.id === optimisticId ? { ...m, status: "failed" } : m));
        }
        return;
      }
    }
    if (!sessionId || !pendingRequests.current.has(requestId) || !canSend()) {
      // The session creation was abandoned by a newer chat (createBackendSession
      // returned null) or the request was cancelled while awaiting; drop it and rollback optimistic message.
      pendingRequests.current.delete(requestId);
      inFlightTurnIds.current.delete(requestId);
      setMessages((current) => current.filter((m) => m.turnId !== requestId));
      return;
    }

    pendingDrafts.current.set(requestId, { sessionId, owner: draftOwner, message: optimisticMessage });
    const currentMeta = preferences.sessions[sessionId];
    if (!currentMeta?.topic) {
      updateSessionMeta(sessionId, { topic: preferences.context.topic_name });
    }
    socketRef.current?.setSession(sessionId);
    socketRef.current?.sendChat(
      sessionId,
      content.trim(),
      requestId,
      preferences.context,
      settings.model_profile,
      attachments?.map((attachment) => attachment.fileId ? { file_id: attachment.fileId, ...(attachment.expectedHash ? { expected_hash: attachment.expectedHash } : {}) } : { file_name: attachment.fileName }),
      thinkingSupported ? settings.thinking_level : undefined,
      knowledgeBookContext,
    );
  }, [activeSessionRef, createBackendSession, inFlightTurnIds, pendingRequests, pendingDrafts, draftOwner, preferences.context, preferences.sessions, setMessages, setRequestError, settings.model_profile, settings.thinking_level, canSend, thinkingSupported, socketRef, updateSessionMeta]);

  const cancel = useCallback(() => {
    const running = [...messages].reverse().find((message) => message.role === "assistant" && ["accepted", "running"].includes(message.status ?? ""));
    if (!running) return;
    if (cancelledTurnIds.current.has(running.turnId)) return;
    cancelledTurnIds.current.add(running.turnId);
    setMessages((current) => current.map((message) => message.turnId === running.turnId && message.role === "assistant"
      ? { ...message, status: "cancelling" }
      : message));
    const settleCancelled = () => {
      inFlightTurnIds.current.delete(running.turnId);
      setMessages((current) => current.map((message) => message.turnId === running.turnId && message.role === "assistant"
        ? { ...message, status: "cancelled", completedAt: new Date().toISOString() }
        : message));
    };
    const armCancellationTimeout = () => {
      window.setTimeout(() => {
        inFlightTurnIds.current.delete(running.turnId);
        setMessages((current) => current.map((message) => (message.turnId === running.turnId || message.clientRequestId === running.turnId)
          && message.role === "assistant"
          && message.status === "cancelling"
          ? { ...message, status: "interrupted", completedAt: new Date().toISOString() }
          : message));
      }, CANCEL_FALLBACK_SETTLE_MS);
    };
    if (running.clientRequestId === running.turnId) {
      // A local request ID is not a server turn ID. If already transmitted,
      // the ACK handler forwards the stop to the assigned turn exactly once.
      if (!pendingDrafts.current.has(running.turnId)) {
        pendingRequests.current.delete(running.turnId);
        settleCancelled();
      } else {
        armCancellationTimeout();
      }
      return;
    }
    const fallbackToSocket = () => {
      socketRef.current?.cancel(running.turnId);
      armCancellationTimeout();
    };
    void Promise.race([
      api.cancelTurn(running.turnId),
      new Promise<never>((_, reject) => window.setTimeout(() => reject(new Error("cancel request timed out")), 1000)),
    ]).then((turn) => {
      if (turn.status === "cancelled") settleCancelled();
      else fallbackToSocket();
    }).catch(fallbackToSocket);
  }, [cancelledTurnIds, inFlightTurnIds, messages, pendingDrafts, pendingRequests, setMessages, socketRef]);

  return { send, cancel };
}
