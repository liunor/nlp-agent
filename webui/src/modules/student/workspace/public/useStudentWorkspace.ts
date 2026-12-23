import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { ApiError, api } from "@/platform/http/api";
import { useOptionalAuth } from "@/platform/auth/AuthContext";
import { StudentSocket } from "@/platform/realtime/client";
import { clearImportedFiles } from "../../components/importedFiles";
import type { AuthSession, ChatMessage, RealtimeRequestError, RuntimeModelProfile } from "@/shared/types";

import { useWorkspaceBootstrap } from "../internal/bootstrap";
import { usePreferencesController } from "../internal/preferences-controller";
import { createRealtimeEventHandler } from "../internal/realtime-reducer";
import { useSessionController } from "../internal/session-controller";
import { useSettingsController } from "../internal/settings-controller";
import { useTurnSender } from "../internal/send-turn";
import { useTurnHistory } from "../internal/turn-history";
import { clearRejectedDrafts, removeRejectedDraft } from "../internal/rejected-drafts";

const REPLY_SILENCE_MS = 8_000;
const FIRST_TEXT_SILENCE_MS = 20_000;
const STATUS_TIMEOUT_MS = 5_000;
const MAX_RECHECK_DELAY_MS = 60_000;

export function useStudentWorkspace() {
  const globalAuth = useOptionalAuth();
  const [authRevision, setAuthRevision] = useState(0);
  const refreshAuthSession = globalAuth?.refreshSession;
  const {
    preferences,
    preferencesRef,
    persistPreferences,
    updateSessionMeta,
    setLearningContext,
    addCategory,
    renameCategory,
    deleteCategory,
  } = usePreferencesController();
  const settingsAccount = globalAuth ? (globalAuth.user?.user_id ?? null) : `embedded:${authRevision}`;
  const { settings, settingsError, selectionPending, selectionSaving, setSelectionPreview, isSelectionReady, initializeSettings, patchSettings, resetSettings, clearSettings } = useSettingsController(settingsAccount);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [requestError, setRequestError] = useState<RealtimeRequestError | null>(null);
  const handleActiveSessionChange = useCallback((sessionId: string | null) => {
    setRequestError(null);
    setMessages([]);
    setLoadingMessages(Boolean(sessionId));
  }, []);
  const clearRequestError = useCallback(() => setRequestError(null), []);
  const handleRequestError = useCallback((message: string) => {
    setRequestError({ code: "session_error", message });
  }, []);
  const {
    sessions,
    setSessions,
    workspaceId,
    setWorkspaceId,
    activeSessionId,
    composerRevision,
    setActiveSessionId,
    selectSession,
    activeSessionRef,
    freshSessionIdsRef,
    loadSessions,
    invalidateSessionLoads,
    createBackendSession,
    startNewChat,
    deleteSession,
    renameSessionTitle,
  } = useSessionController({
    accountKey: settingsAccount,
    preferences,
    persistPreferences,
    updateSessionMeta,
    onRequestError: handleRequestError,
    onActiveSessionChange: handleActiveSessionChange,
  });
  const [modelProfiles, setModelProfiles] = useState<Record<string, RuntimeModelProfile>>({});
  const [authSession, setAuthSession] = useState<AuthSession | null>(null);
  const [bootStatus, setBootStatus] = useState<"loading" | "ready" | "unauthenticated" | "error">("loading");
  const [error, setError] = useState("");
  const [socketStatus, setSocketStatus] = useState<"connecting" | "connected" | "reconnecting" | "offline">("connecting");
  const socketRef = useRef<StudentSocket | null>(null);
  const pendingRequests = useRef(new Map<string, string>());
  const pendingDrafts = useRef(new Map<string, { sessionId: string; owner: string | null; message: ChatMessage }>());
  const inFlightTurnIds = useRef(new Set<string>());
  const cancelledTurnIds = useRef(new Set<string>());
  const loadGenerationRef = useRef(0);

  const authenticatedUserId = globalAuth !== null
    ? globalAuth.user?.user_id ?? null
    : authSession?.user_id ?? null;
  const loadTurns = useTurnHistory({
    activeSessionRef,
    socketRef,
    preferencesRef,
    inFlightTurnIds,
    loadGenerationRef,
    draftOwner: authenticatedUserId,
    setMessages,
    setLoadingMessages,
    updateSessionMeta,
  });
  const previousAuthenticatedUserIdRef = useRef<string | null>(null);
  useLayoutEffect(() => {
    const previousUserId = previousAuthenticatedUserIdRef.current;
    if (previousUserId !== null && previousUserId !== authenticatedUserId) {
      invalidateSessionLoads();
      loadGenerationRef.current += 1;
      pendingRequests.current.clear();
      pendingDrafts.current.clear();
      inFlightTurnIds.current.clear();
      cancelledTurnIds.current.clear();
      freshSessionIdsRef.current.clear();
      socketRef.current?.close();
      socketRef.current = null;
      startNewChat();
      setSessions([]);
      setAuthSession(null);
      setRequestError(null);
      setError("");
      setBootStatus("loading");
    }
    previousAuthenticatedUserIdRef.current = authenticatedUserId;
  }, [authenticatedUserId, cancelledTurnIds, freshSessionIdsRef, handleRequestError, inFlightTurnIds, invalidateSessionLoads, pendingRequests, setSessions, startNewChat]);
  const handleEvent = useMemo(
    // The factory stores refs for the socket callback; it does not read them during render.
    // eslint-disable-next-line react-hooks/refs
    () => createRealtimeEventHandler({
      socketRef,
      activeSessionRef,
      pendingRequests,
      pendingDrafts,
      inFlightTurnIds,
      cancelledTurnIds,
      setMessages,
      setActiveSessionId,
      setRequestError,
      persistPreferences,
      updateSessionMeta,
      loadSessions,
      loadTurns,
    }),
    [activeSessionRef, cancelledTurnIds, inFlightTurnIds, loadSessions, loadTurns, persistPreferences, setActiveSessionId, socketRef, updateSessionMeta],
  );

  const cancelBootstrap = useWorkspaceBootstrap({
    authRevision,
    authProviderPresent: globalAuth !== null,
    initialSession: globalAuth?.user ?? undefined,
    loadSessions,
    initializeSettings,
    setModelProfiles,
    setWorkspaceId,
    setAuthSession,
    setBootStatus,
    setError,
  });

  useLayoutEffect(() => {
    loadGenerationRef.current += 1;
    activeSessionRef.current = null;
    pendingRequests.current.clear();
    pendingDrafts.current.clear();
    inFlightTurnIds.current.clear();
    cancelledTurnIds.current.clear();
    let active = true;
    queueMicrotask(() => {
      if (!active) return;
      setSessions([]);
      setActiveSessionId(null);
      setMessages([]);
      setAuthSession(null);
      setRequestError(null);
    });
    return () => { active = false; };
  }, [settingsAccount, activeSessionRef, setActiveSessionId, setSessions]);

  useEffect(() => {
    if (bootStatus !== "ready") return;
    const socket = new StudentSocket(
      handleEvent,
      setSocketStatus,
      undefined,
      async () => {
        await refreshAuthSession?.();
        const sessionId = activeSessionRef.current;
        if (sessionId) await loadTurns(sessionId);
      },
    );
    socketRef.current = socket;
    socket.setSession(activeSessionRef.current);
    socket.connect();

    return () => {
      socket.close();
      socketRef.current = null;
    };
  }, [activeSessionRef, bootStatus, refreshAuthSession, handleEvent, loadTurns]);

  useEffect(() => {
    // AuthProvider is the single global 401 boundary. If a request made by
    // this workspace discovers a revoked/changed session, stop the socket and
    // return the workspace to its unauthenticated recovery state as well.
    if (globalAuth?.isAuthenticated !== false || !authSession?.user_id) return;
    let active = true;
    queueMicrotask(() => {
      if (!active) return;
      socketRef.current?.close();
      socketRef.current = null;
      setAuthSession(null);
      setSessions([]);
      setActiveSessionId(null);
      setMessages([]);
      setModelProfiles({});
      setBootStatus("unauthenticated");
    });
    return () => { active = false; };
  }, [authSession?.user_id, globalAuth?.isAuthenticated, setActiveSessionId, setSessions]);

  useEffect(() => {
    loadGenerationRef.current += 1;
    // A stop requested before the send ACK still needs its server turn ID,
    // even if the student has already opened another conversation.
    for (const id of cancelledTurnIds.current) {
      if (!pendingRequests.current.has(id)) cancelledTurnIds.current.delete(id);
    }
    const freshSession = activeSessionId ? freshSessionIdsRef.current.has(activeSessionId) : false;
    if (!freshSession) setMessages([]);
    setLoadingMessages(Boolean(activeSessionId && !freshSession));
    socketRef.current?.setSession(activeSessionId);
    let active = true;
    queueMicrotask(() => {
      if (!active) return;
      if (activeSessionId && freshSessionIdsRef.current.delete(activeSessionId)) {
        setLoadingMessages(false);
      } else if (activeSessionId) void loadTurns(activeSessionId).catch((reason: unknown) => {
        if (!active || activeSessionRef.current !== activeSessionId) return;
        if (reason instanceof TypeError || (reason instanceof ApiError && (reason.status === 408 || reason.status >= 500))) {
          setRequestError({ code: "history_unavailable", message: "暂时无法读取学习记录。", recoverySessionId: activeSessionId });
        } else {
          setError(String(reason));
        }
      });
      else {
        setLoadingMessages(false);
      }
    });
    return () => { active = false; };
  }, [activeSessionId, activeSessionRef, freshSessionIdsRef, loadTurns]);

  const isRunning = messages.some((message) => message.role === "assistant" && ["accepted", "running", "cancelling"].includes(message.status ?? ""));
  const { send, cancel } = useTurnSender({
    canSend: () => !isRunning && !loadingMessages && socketStatus === "connected"
      && isSelectionReady(settings) && (!(modelProfiles[settings.model_profile]?.supported_levels?.length) || (modelProfiles[settings.model_profile]?.supported_levels ?? []).includes(settings.thinking_level)),
    thinkingSupported: Boolean(modelProfiles[settings.model_profile]?.supported_levels?.length),
    activeSessionRef,
    socketRef,
    pendingRequests,
    pendingDrafts,
    draftOwner: authenticatedUserId,
    inFlightTurnIds,
    cancelledTurnIds,
    preferences,
    settings,
    messages,
    createBackendSession,
    updateSessionMeta,
    setMessages,
    setRequestError,
  });
  const activeMeta = activeSessionId ? preferences.sessions[activeSessionId] ?? {} : {};
  const isCancelling = messages.some((message) => message.role === "assistant" && message.status === "cancelling");

  // A restored rejected draft can follow the active assistant in history.
  const lastReply = messages.at(-1)?.role === "assistant" ? messages.at(-1)
    : [...messages].reverse().find((message) => message.role === "assistant");
  useEffect(() => {
    // A live socket can miss both final frames. Check only confirmed IDs,
    // serially, until a terminal record or fresh socket activity arrives.
    if (!activeSessionId || loadingMessages || socketStatus !== "connected"
      || !lastReply || (lastReply.status !== "running" && lastReply.status !== "accepted")
      || lastReply.turnId === lastReply.clientRequestId) return;
    const { turnId } = lastReply;
    let disposed = false;
    let request: AbortController | undefined;
    let delay = REPLY_SILENCE_MS;
    let timer: number;
    const check = async () => {
      const controller = new AbortController();
      request = controller;
      timer = window.setTimeout(() => controller.abort(), STATUS_TIMEOUT_MS);
      const turn = await api.getTurn(turnId, controller.signal).catch(() => null);
      window.clearTimeout(timer);
      if (disposed || activeSessionRef.current !== activeSessionId || cancelledTurnIds.current.has(turnId)) return;
      if (turn && (turn.session_id !== activeSessionId || turn.turn_id !== turnId)) return;
      if (!turn || controller.signal.aborted || turn.status === "accepted" || turn.status === "running") {
        timer = window.setTimeout(check, delay);
        delay = Math.min(delay * 2, MAX_RECHECK_DELAY_MS);
        return;
      }
      if (!["completed", "cancelled", "failed", "interrupted"].includes(turn.status)) return;
      handleEvent({
        v: "1", session_id: activeSessionId, turn_id: turnId,
        type: turn.status === "completed" ? "chat.completed" : turn.status === "cancelled" ? "chat.cancelled" : "chat.error",
        timestamp: turn.completed_at ?? new Date().toISOString(),
        payload: { status: turn.status, content: turn.final_text, error_kind: turn.error_kind },
      });
    };
    timer = window.setTimeout(check, lastReply.content ? REPLY_SILENCE_MS : FIRST_TEXT_SILENCE_MS);
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      request?.abort();
    };
  }, [activeSessionId, activeSessionRef, handleEvent, lastReply, loadingMessages, socketStatus]);

const authenticate = useCallback(async (username: string, password: string) => {
  const result = globalAuth
    ? await globalAuth.login(username, password)
    : await api.login(username, password);

  setError("");
  setRequestError(null);
  return result;
}, [globalAuth]);
  const retryAuthentication = useCallback(() => {
    setError("");
    setRequestError(null);
    setBootStatus("loading");
    cancelBootstrap();
    setAuthRevision((current) => current + 1);
  }, [cancelBootstrap]);

  const logout = useCallback(async () => {
    cancelBootstrap();
    clearRejectedDrafts(authenticatedUserId);
    clearSettings();
    setBootStatus("unauthenticated");
    clearImportedFiles(authSession?.user_id ?? null, workspaceId);
    try {
      if (globalAuth) await globalAuth.logout();
      else await api.logout();
    } catch (err) {
      console.error("Logout failed:", err);
    } finally {
      socketRef.current?.close();
      setAuthSession(null);
      setSessions([]);
      setActiveSessionId(null);
      setMessages([]);
      setModelProfiles({});
      setBootStatus("unauthenticated");
      // Redirect to login page
      window.location.href = "/";
    }
  }, [authSession, authenticatedUserId, cancelBootstrap, clearSettings, globalAuth, setActiveSessionId, setSessions, workspaceId]);

  return {
    sessions,
    workspaceId,
    activeSessionId,
    composerRevision,
    setActiveSessionId,
    selectSession,
    messages,
    lastReply,
    preferences,
    activeMeta,
    settings,
    modelProfiles,
    supportedThinkingLevels: modelProfiles[settings.model_profile]?.supported_levels ?? [],
    settingsError,
    selectionPending,
    selectionSaving,
    setSelectionPreview,
    bootStatus,
    error,
    requestError,
    clearRequestError,
    dismissRejected: (id: string) => {
      if (activeSessionId) removeRejectedDraft(authenticatedUserId, activeSessionId, id);
      setMessages((current) => current.filter((message) => message.id !== id || message.status !== "failed"));
    },
    socketStatus,
    loadingMessages,
    isRunning,
    isCancelling,
    startNewChat,
    ensureSession: createBackendSession,
    send,
    cancel,
    deleteSession,
    renameSessionTitle,
    updateSessionMeta,
    setLearningContext,
    addCategory,
    renameCategory,
    deleteCategory,
    patchSettings,
    resetSettings,
    refresh: loadSessions,
    authenticate,
    retryAuthentication,
    authSession,
    logout,
  };
}
