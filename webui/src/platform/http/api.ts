import type { TeacherQuestionActivity } from "@/shared/types";
import type { AuthSession, AuthorizationAuditListResponse, AuthorizationAuditSummary, ClassroomCreatedResponse, ClassroomJoinCodeResponse, ClassroomSummary, DeveloperRuntimeHealth, DeveloperSnapshot, DistributeTeacherBookRequest, DistributeTeacherBookResponse, DistributeTeacherBookTargetsResponse, FeedbackCategory, FeedbackDailyState, FeedbackPriority, FeedbackStatus, FeedbackThread, FeedbackThreadList, JoinRequest, JoinRequestListResponse, LearningBookNavigationItem, LearningBookPage, QuotaAdjustment, QuotaAlert, QuotaArchiveBatch, QuotaBillingRecord, QuotaBillingStatementInput, QuotaBinding, QuotaBucketCandidate, QuotaBucketReplay, QuotaCreditOperation, QuotaCreditOperationInput, QuotaDailyRollup, QuotaGrant, QuotaPolicy, QuotaPolicyExplanation, QuotaPolicyUpdateInput, QuotaPricingRule, QuotaRoleCreditOperationInput, QuotaRoleCreditOperationResult, QuotaSnapshot, QuotaUsageSnapshot, RbacPermission, RbacRole, ReleaseNoteEntry, SessionListResponse, SettingsRuntime, SystemMenu, TeacherAIAnalysisResult, TeacherBookArchiveImportPreview, TeacherBookAssetInput, TeacherBookFile, TeacherBookImportPreview, TeacherBookNavigationItem, TeacherBookPage, TeacherCatalog, TeacherOverview, TeacherAnalysisAnnotations, TeachingGoals, SessionSummary, TurnRecord, UserSettings, UserListResponse, UserProfile, WhiteboardLibraryItem, Workspace, WorkspaceMember } from "@/shared/types";
import { AUTH_EXPIRED_EVENT, AUTH_REQUIRED_EVENT } from "@/platform/auth/auth-events";

export { AUTH_EXPIRED_EVENT, AUTH_REQUIRED_EVENT } from "@/platform/auth/auth-events";

const API_ROOT = "/api/v1";

export interface AuthRequiredEventDetail {
  code: string;
  message: string;
}

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly code?: string,
    public readonly retryAfterSeconds?: number,
  ) {
    super(message);
  }
}

let csrfToken = "";
let authRequest: Promise<AuthSession> | null = null;
let authGeneration = 0;
let authMutation: Promise<void> | null = null;
const AUTH_CHANGED_STORAGE_KEY = "nova:auth-changed";

export function clearCsrfToken(): void {
  csrfToken = "";
}

export class AuthStateChangedError extends Error {
  constructor() {
    super("登录状态已更新，请重试。");
  }
}

export function getAuthGeneration(): number {
  return authGeneration;
}

function beginAuthChange(): number {
  authGeneration += 1;
  authRequest = null;
  return authGeneration;
}

function notifyAuthChanged(): void {
  // Only a change notification is stored, never session data or tokens.
  try {
    window.localStorage.setItem(AUTH_CHANGED_STORAGE_KEY, `${Date.now()}:${Math.random()}`);
  } catch {
    // Disabled browser storage must not fail a successful login/logout.
  }
}

export function subscribeAuthChanges(listener: () => void): () => void {
  const changed = (event: StorageEvent) => {
    if (event.key !== AUTH_CHANGED_STORAGE_KEY || !event.newValue || event.newValue === event.oldValue) return;
    beginAuthChange();
    csrfToken = "";
    listener();
  };
  window.addEventListener("storage", changed);
  return () => window.removeEventListener("storage", changed);
}

function runAuthMutation<T>(operation: () => Promise<T>): Promise<T> {
  // Login/logout responses can set cookies, so keep those operations in order.
  const result = authMutation ? authMutation.then(operation) : operation();
  const settled = result.then(() => undefined, () => undefined);
  authMutation = settled;
  void settled.then(() => {
    if (authMutation === settled) authMutation = null;
  });
  return result;
}

interface RequestOptions {
  /** 401 表示业务错误（如密码错误）而非会话过期：不广播全局 auth-expired 事件、不清除 CSRF 令牌。 */
  ignoreAuthExpired?: boolean;
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  retryCsrf = true,
  options: RequestOptions = {},
): Promise<T> {
  const requestGeneration = authGeneration;
  const requestCsrfToken = csrfToken;
  const requestStartedDuringAuthMutation = authMutation !== null;
  const method = (init.method ?? "GET").toUpperCase();
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) {
    if (!(init.body instanceof FormData)) {
      headers.set("Content-Type", "application/json");
    }
  }
  if (!["GET", "HEAD", "OPTIONS"].includes(method) && csrfToken) {
    headers.set("X-CSRF-Token", csrfToken);
  }
  const response = await fetch(`${API_ROOT}${path}`, {
    ...init,
    headers,
    credentials: "include",
  });
  // A completed fetch may race with an account change. In particular, an old
  // settings 401 must not dispatch an authentication reset into the new account.
  init.signal?.throwIfAborted();
  if (!response.ok) {
    const problem = await response.json().catch(() => ({})) as { detail?: unknown; title?: string; code?: string };
    init.signal?.throwIfAborted();
    const nestedDetail = typeof problem.detail === "object" && problem.detail !== null
      ? problem.detail as { code?: string; detail?: string; message?: string }
      : null;
    const code = problem.code ?? nestedDetail?.code;
    const message = typeof problem.detail === "string"
      ? problem.detail
      : nestedDetail?.detail ?? nestedDetail?.message ?? problem.title ?? `HTTP ${response.status}`;
    if (
      response.status === 403 &&
      code === "csrf_rejected" &&
      retryCsrf &&
      !["GET", "HEAD", "OPTIONS"].includes(method) &&
      path !== "/auth/session" &&
      path !== "/auth/login" &&
      requestGeneration === authGeneration &&
      requestCsrfToken === csrfToken &&
      !authMutation
    ) {
      await ensureAuth();
      if (requestGeneration !== authGeneration) throw new AuthStateChangedError();
      return request<T>(path, init, false, options);
    }
    const currentAuthFailure = response.status === 401 &&
      requestGeneration === authGeneration &&
      !requestStartedDuringAuthMutation &&
      !authMutation &&
      !path.startsWith("/auth/login") &&
      !options.ignoreAuthExpired &&
      typeof window !== "undefined";
    if (currentAuthFailure) {
      if (
        requestCsrfToken &&
        requestCsrfToken === csrfToken &&
        path !== "/auth/session" &&
        path !== "/auth/login"
      ) {
        beginAuthChange();
        csrfToken = "";
        window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT));
      }
      clearCsrfToken();
      window.dispatchEvent(new CustomEvent<AuthRequiredEventDetail>(AUTH_REQUIRED_EVENT, {
        detail: { code: code ?? "authentication_required", message },
      }));
    }
    const seconds = Number(response.headers.get("Retry-After"));
    const retryAfterSeconds = Number.isFinite(seconds) && seconds > 0 ? Math.ceil(seconds) : undefined;
    const resolvedMessage = response.status === 429 && code === "login_rate_limited"
      ? retryAfterSeconds ? `登录尝试过多，请等待 ${retryAfterSeconds} 秒后重试。` : "登录尝试过多，请稍后重试。"
      : code === "email_gateway_failed"
        ? "邮件发送失败，请稍后重试；若持续失败，请联系管理员。"
        : message;
    throw new ApiError(resolvedMessage, response.status, code, retryAfterSeconds);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export function ensureAuth(): Promise<AuthSession> {
  if (authRequest) return authRequest;
  const generation = authGeneration;
  const restore = () => {
    if (generation !== authGeneration) throw new AuthStateChangedError();
    return request<AuthSession>("/auth/session");
  };
  const pending = (authMutation ? authMutation.then(restore) : restore())
    .then((session) => {
      if (generation !== authGeneration) throw new AuthStateChangedError();
      csrfToken = session.csrf_token;
      return session;
    })
    .finally(() => {
      if (authRequest === pending) authRequest = null;
    });
  authRequest = pending;
  return pending;
}

export interface UploadResponse {
  file_name: string;
  url: string;
  media_type: string;
  size_bytes: number;
  width: number;
  height: number;
  sha256: string;
}

export type StorageUsageState = "normal" | "warning" | "critical" | "full";

export interface StorageUsageBucket {
  used_bytes: number;
  committed_used_bytes?: number;
  reserved_bytes?: number;
  quota_bytes: number;
  used_ratio: number;
  state: StorageUsageState;
}

export interface StorageUsage {
  role: string;
  core: StorageUsageBucket;
  files: StorageUsageBucket;
  files_count: number;
  max_file_bytes: number;
  max_items: number;
}

export interface StorageFile {
  sha256?: string;
  id: string;
  kind: "file" | "folder";
  name: string;
  mime_type: string | null;
  size_bytes: number;
  created_at: string | null;
  updated_at: string | null;
  deleted_at?: string | null;
}

export interface FileTransferRecipient {
  identity_id: string;
  display_name: string;
}

export interface FileTransfer {
  id: string;
  status: "pending" | "accepted" | "rejected" | "cancelled" | "expired" | "failed";
  file_name?: string;
  size_bytes?: number;
  accepted_file_id?: string | null;
  recipient_workspace_id?: string | null;
  sender?: FileTransferRecipient;
  recipient?: FileTransferRecipient;
  is_unread?: boolean;
  created_at?: string;
  expires_at?: string;
}

export interface FileTransferUnreadSummary {
  pending_count: number;
  unseen_accepted_count: number;
  unread_count: number;
  notification_version: number;
}

export interface DistributionTargetRole {
  code: string;
  name: string;
  description: string;
}

export interface DistributionTargetClassroom {
  id: string;
  name: string;
  workspace_id: string;
  student_count: number;
}

export interface DistributionTargetsResponse {
  scope: "global" | "own_classrooms";
  summary: {
    student_count: number;
    guest_count?: number;
    admin_count?: number;
    total_user_count: number;
  };
  roles: DistributionTargetRole[];
  classrooms: DistributionTargetClassroom[];
}

export interface FileDistributionRequest {
  source_file_id: string;
  target_type: "all_students" | "all_users" | "all_guests" | "all_admins" | "role" | "classroom" | "user" | string;
  target_value?: string | null;
  direct_delivery?: boolean;
  workspace_id?: string;
}

export interface FileDistributionFailure {
  user_id: string;
  display_name: string;
  identity_id: string;
  reason: string;
}

export interface FileDistributionResponse {
  distribution_id: string;
  source_file_id: string;
  file_name: string;
  size_bytes: number;
  target_type: string;
  target_value?: string | null;
  target_label: string;
  direct_delivery: boolean;
  total_targets: number;
  success_count: number;
  failed_count: number;
  failures: FileDistributionFailure[];
  created_at: string;
}

export interface FileDistributionHistoryItem {
  id: string;
  file_name: string;
  size_bytes: number;
  target_type: string;
  target_value?: string | null;
  target_label: string;
  direct_delivery: boolean;
  total_count: number;
  success_count: number;
  failed_count: number;
  status: string;
  details: FileDistributionFailure[];
  created_at: string;
}


export interface ClassroomInput {
  path: string;
  sha256: string;
  content_b64: string;
}

export interface ClassroomTask {
  task_id: string;
  status: "queued" | "preparing" | "running" | "collecting" | "recovering" | "cancelling" | "completed" | "failed" | "cancelled" | "expired" | "timed_out";
  created_at: string;
  wait_until: string;
  stdout: string;
  stderr: string;
  output_truncated: boolean;
  artifact_ids: string[];
}

export interface SandboxRuntimeProfile {
  id: string;
  runtime: string;
  isolation: string;
  python_version: string;
  kernel_version: string;
  pytorch_version: string;
  pytorch_device: string;
}

export interface SandboxRuntimeUsage {
  ticket?: string;
  cpu_percent: number | null;
  memory_percent: number | null;
  sampled_at: string | null;
}

export async function uploadAttachment(
  sessionId: string,
  file: File,
): Promise<UploadResponse> {
  const form = new FormData();
  form.append("session_id", sessionId);
  form.append("file", file);
  return request<UploadResponse>("/uploads", {
    method: "POST",
    body: form,
  });
}

function storageQuery(workspaceId?: string, parentId?: string) {
  const query = new URLSearchParams();
  if (workspaceId) query.set("workspace_id", workspaceId);
  if (parentId) query.set("parent_id", parentId);
  return query.size ? `?${query.toString()}` : "";
}

export function storageFileDownloadUrl(fileId: string, workspaceId?: string) {
  return `${API_ROOT}/storage/files/${encodeURIComponent(fileId)}/download${storageQuery(workspaceId)}`;
}

export interface StorageFilePreview {
  content: string;
  truncated: boolean;
  mime_type: string | null;
  bytes_read: number;
}

export function readStorageFile(fileId: string, workspaceId?: string): Promise<StorageFilePreview> {
  return request<StorageFilePreview>(`/storage/files/${encodeURIComponent(fileId)}/preview${storageQuery(workspaceId)}`);
}

export interface FileContent {
  content: string;
  blocks: Array<{ kind: string; number: number; text: string; truncated: boolean; needs_ocr: boolean }>;
  sha256: string;
  unit: string;
  offset: number;
  next_offset: number | null;
  next_char_offset?: number;
  char_offset?: number;
  truncated: boolean;
  warnings: string[];
}

export const api = {
  readFileContent: (fileId: string, workspaceId?: string, offset = 0, expectedHash?: string, charOffset = 0) => {
    const query = new URLSearchParams({ offset: String(offset), char_offset: String(charOffset) });
    if (workspaceId) query.set("workspace_id", workspaceId);
    if (expectedHash) query.set("expected_hash", expectedHash);
    return request<FileContent>(`/storage/files/${encodeURIComponent(fileId)}/content?${query}`);
  },
  login: async (username: string, password: string) => {
    const generation = beginAuthChange();
    return runAuthMutation(async () => {
      if (generation !== authGeneration) throw new AuthStateChangedError();
      const session = await request<AuthSession>("/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
      if (generation !== authGeneration) throw new AuthStateChangedError();
      csrfToken = session.csrf_token;
      notifyAuthChanged();
      return session;
    });
  },
  logout: async () => {
    const generation = beginAuthChange();
    return runAuthMutation(async () => {
      if (generation !== authGeneration) throw new AuthStateChangedError();
      try {
        await request<void>("/auth/session", { method: "DELETE" });
      } finally {
        if (generation === authGeneration) {
          csrfToken = "";
          notifyAuthChanged();
        }
      }
    });
  },
  getAuthSession: ensureAuth,
  getStorageUsage: (workspaceId?: string) => request<StorageUsage>(`/storage/usage${storageQuery(workspaceId)}`),
  listStorageFiles: (workspaceId?: string, parentId?: string) => request<{ items: StorageFile[] }>(`/storage/files${storageQuery(workspaceId, parentId)}`),
  listStorageTrash: (workspaceId?: string) => request<{ items: StorageFile[] }>(`/storage/trash${storageQuery(workspaceId)}`),
  readStorageFile,
  createStorageFolder: (name: string, workspaceId?: string, parentId?: string) => request<StorageFile>(`/storage/folders${storageQuery(workspaceId, parentId)}`, {
    method: "POST",
    body: JSON.stringify({ name, parent_id: parentId ?? null }),
  }),
  uploadStorageFile: async (file: File, workspaceId?: string, parentId?: string, idempotencyKey?: string, signal?: AbortSignal) => {
    const form = new FormData();
    form.append("file", file);
    if (idempotencyKey) form.append("idempotency_key", idempotencyKey);
    if (parentId) form.append("parent_id", parentId);
    if (workspaceId) form.append("workspace_id", workspaceId);
    const uploaded = await request<StorageFile>("/storage/files", { method: "POST", body: form, signal });
    if (!idempotencyKey) return uploaded;
    return request<StorageFile>(`/storage/files/${encodeURIComponent(uploaded.id)}/confirm${storageQuery(workspaceId)}`, { method: "POST", signal });
  },
  renameStorageFile: (fileId: string, name: string, workspaceId?: string) => request<StorageFile>(`/storage/files/${encodeURIComponent(fileId)}${storageQuery(workspaceId)}`, {
    method: "PATCH",
    body: JSON.stringify({ name }),
  }),
  deleteStorageFile: (fileId: string, workspaceId?: string) => request<void>(`/storage/files/${encodeURIComponent(fileId)}${storageQuery(workspaceId)}`, { method: "DELETE" }),
  restoreStorageFile: (fileId: string, workspaceId?: string) => request<StorageFile>(`/storage/trash/${encodeURIComponent(fileId)}/restore${storageQuery(workspaceId)}`, { method: "POST" }),
  permanentlyDeleteStorageFile: (fileId: string, workspaceId?: string) => request<void>(`/storage/trash/${encodeURIComponent(fileId)}${storageQuery(workspaceId)}`, { method: "DELETE" }),
  lookupTransferRecipient: (identityId: string) => request<FileTransferRecipient>(`/storage/transfer-recipients/${encodeURIComponent(identityId.trim())}`),
  preflightFileTransfer: (input: { source_file_id: string; recipient_identity_id: string; workspace_id?: string }) => request<{ can_receive: boolean; reason: string | null }>("/storage/transfers/preflight", { method: "POST", body: JSON.stringify(input) }),
  createFileTransfer: (input: { source_file_id: string; recipient_identity_id: string; workspace_id?: string; idempotency_key: string }) => request<FileTransfer>("/storage/transfers", { method: "POST", body: JSON.stringify(input) }),
  listFileTransfers: (box: "incoming" | "outgoing") => request<{ items: FileTransfer[] }>(`/storage/transfers?box=${box}`),
  getFileTransferSummary: () => request<{ pending_count: number; notification_version: number }>("/storage/transfers/summary"),
  getFileTransferUnreadSummary: () => request<FileTransferUnreadSummary>("/storage/transfers/unread-summary"),
  markFileTransfersSeen: () => request<{ ok: boolean; updated: number }>("/storage/transfers/mark-seen", { method: "POST", body: "{}" }),
  acceptFileTransfer: (transferId: string) => request<FileTransfer>(`/storage/transfers/${encodeURIComponent(transferId)}/accept`, { method: "POST", body: "{}" }),
  rejectFileTransfer: (transferId: string) => request<FileTransfer>(`/storage/transfers/${encodeURIComponent(transferId)}/reject`, { method: "POST", body: "{}" }),
  cancelFileTransfer: (transferId: string) => request<FileTransfer>(`/storage/transfers/${encodeURIComponent(transferId)}/cancel`, { method: "POST", body: "{}" }),
  getDistributionTargets: () => request<DistributionTargetsResponse>("/storage/distribution-targets"),
  distributeFile: (input: FileDistributionRequest) =>
    request<FileDistributionResponse>("/storage/transfers/distribute", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  listDistributionHistory: (limit = 50) =>
    request<{ items: FileDistributionHistoryItem[] }>(`/storage/distribution-history?limit=${limit}`),
  getClassroomMode: () => request<{ enabled: boolean; accepting_tasks: boolean }>("/sandbox/classroom-mode"),
  submitClassroomTask: (source: string, requestKey: string, inputs?: ClassroomInput[]) =>
    request<ClassroomTask>("/sandbox/tasks", {
      method: "POST", body: JSON.stringify({ source, request_key: requestKey, inputs }),
    }),
  getClassroomTask: (taskId: string, signal?: AbortSignal) =>
    request<ClassroomTask>(`/sandbox/tasks/${encodeURIComponent(taskId)}`, { signal }),
  cancelClassroomTask: (taskId: string) =>
    request<ClassroomTask>(`/sandbox/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST" }),
  ensureSandboxLease: () => request<{
    phase: number;
      runtime_available: boolean;
      environment: { id: string; status: string; generation: number; profile: string } | null;
      lease: { id: string; state: string; generation: number; expires_at: string } | null;
      runtime: { id: string; generation: number; ticket: string | null } | { kind: "inmemory"; ticket: null } | null;
      runtime_profile: SandboxRuntimeProfile;
      pool_status?: string;
      pool_reason?: string;
    }>("/sandbox/lease", { method: "POST" }),
  executeSandbox: (source: string, ticket: string | null) => request<{ status?: string; stdout: string; stderr: string; ticket?: string; execution_id?: string; execution_metrics?: { duration_ms: number; output_bytes: number }; artifacts?: Array<{ id: string; mime_type: string }> }>("/sandbox/execute", { method: "POST", body: JSON.stringify({ source, ticket }) }),
  getSandboxUsage: (ticket: string | null) => request<SandboxRuntimeUsage>("/sandbox/usage", { method: "POST", body: JSON.stringify({ ticket }) }),
  restartSandbox: (ticket: string | null) => request<{ status: string; ticket?: string | null }>("/sandbox/restart", { method: "POST", body: JSON.stringify({ ticket }) }),
  replaySandboxEvents: (executionId: string, afterEventId?: string) => request<{ execution_id: string; events: Array<{ event_id: string; seq: number | string; type: string; payload: { text?: string } }> }>(`/sandbox/executions/${encodeURIComponent(executionId)}/events${afterEventId ? `?after_event_id=${encodeURIComponent(afterEventId)}` : ""}`),
  getSandboxArtifactUrl: (artifactId: string) => request<{ url: string }>(`/sandbox/artifacts/${encodeURIComponent(artifactId)}/access`),
  createWsTicket: () => request<{ ticket: string; expires_in: number }>("/auth/ws-ticket", { method: "POST", body: "{}" }),
  listSessions: (params?: { limit?: number; offset?: number }) => {
    const query = new URLSearchParams();
    if (params?.limit != null) query.set("limit", String(params.limit));
    if (params?.offset != null) query.set("offset", String(params.offset));
    const suffix = query.size > 0 ? `?${query.toString()}` : "";
    return request<SessionListResponse>(`/sessions${suffix}`);
  },
  getUsage: (days = 30, workspaceId?: string, granularity: "day" | "week" = "day") => request<QuotaUsageSnapshot>(`/usage/me?days=${encodeURIComponent(String(days))}&granularity=${granularity}${workspaceId ? `&workspace_id=${encodeURIComponent(workspaceId)}` : ""}`),
  getQuota: (workspaceId?: string) => request<{ quota: QuotaSnapshot; policy: QuotaPolicyExplanation | null }>(`/quota/me${workspaceId ? `?workspace_id=${encodeURIComponent(workspaceId)}` : ""}`),
  createSession: (workspaceId = "default") =>
    request<SessionSummary>("/sessions", {
      method: "POST",
      body: JSON.stringify({ workspace_id: workspaceId }),
    }),
  deleteSession: (sessionId: string) =>
    request<void>(`/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" }),
  renameSession: (sessionId: string, title: string) =>
    request<{ session_id: string; title: string }>(`/sessions/${encodeURIComponent(sessionId)}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    }),
  listTurns: (sessionId: string) =>
    request<{ items: TurnRecord[] }>(`/sessions/${encodeURIComponent(sessionId)}/turns?limit=500`),
  getTurn: (turnId: string, signal?: AbortSignal) =>
    request<TurnRecord>(`/chat/turns/${encodeURIComponent(turnId)}`, { signal, cache: "no-store" }),
  cancelTurn: (turnId: string) =>
    request<TurnRecord>(`/chat/turns/${encodeURIComponent(turnId)}/cancel`, { method: "POST" }),
  getSettings: (signal?: AbortSignal, expectedUserId?: string) => request<{ preferences: { settings?: Partial<UserSettings> }; runtime: SettingsRuntime }>("/settings", {
    signal, headers: expectedUserId ? { "X-Settings-Account": expectedUserId } : undefined,
  }),
  updateSettings: (settings: Partial<UserSettings>, signal?: AbortSignal, expectedUserId?: string) =>
    request<{ settings: Partial<UserSettings> }>("/settings", {
      method: "PATCH",
      body: JSON.stringify(settings),
      signal,
      headers: expectedUserId ? { "X-Settings-Account": expectedUserId } : undefined,
    }),
  submitFeedback: (body: string, category?: FeedbackCategory) => request<{ thread_id: string; remaining: number; daily_limit: number }>("/feedback", { method: "POST", body: JSON.stringify({ body, category }) }),
  getFeedbackDailyState: () => request<FeedbackDailyState>("/feedback/daily-state"),
  markOwnFeedbackRead: () => request<{ ok: boolean; updated: boolean }>("/feedback/read", { method: "POST" }),
  getOwnFeedback: (params?: { limit?: number; offset?: number }) => {
    const query = new URLSearchParams();
    if (params?.limit != null) query.set("limit", String(params.limit));
    if (params?.offset != null) query.set("offset", String(params.offset));
    const suffix = query.size > 0 ? `?${query.toString()}` : "";
    return request<FeedbackThread & { thread_id: string | null }>(`/feedback${suffix}`);
  },
  listFeedback: (params?: { limit?: number; offset?: number; q?: string; status?: FeedbackStatus; category?: FeedbackCategory; priority?: FeedbackPriority; sort?: "latest" | "oldest" | "unread" }) => {
    const query = new URLSearchParams();
    if (params?.limit != null) query.set("limit", String(params.limit));
    if (params?.offset != null) query.set("offset", String(params.offset));
    if (params?.q) query.set("q", params.q);
    if (params?.status) query.set("status", params.status);
    if (params?.category) query.set("category", params.category);
    if (params?.priority) query.set("priority", params.priority);
    if (params?.sort) query.set("sort", params.sort);
    const suffix = query.size > 0 ? `?${query.toString()}` : "";
    return request<FeedbackThreadList>(`/developer/feedback${suffix}`);
  },
  getFeedback: (threadId: string, params?: { limit?: number; offset?: number }) => {
    const query = new URLSearchParams();
    if (params?.limit != null) query.set("limit", String(params.limit));
    if (params?.offset != null) query.set("offset", String(params.offset));
    const suffix = query.size > 0 ? `?${query.toString()}` : "";
    return request<FeedbackThread>(`/developer/feedback/${encodeURIComponent(threadId)}${suffix}`);
  },
  markFeedbackRead: (threadId: string, messageId: string) => request<{ ok: boolean }>(`/developer/feedback/${encodeURIComponent(threadId)}/read`, { method: "POST", body: JSON.stringify({ read_through_message_id: messageId }) }),
  markFeedbackThreadsRead: (threadIds: string[]) => request<{ ok: boolean; updated: number }>("/developer/feedback/bulk-read", { method: "POST", body: JSON.stringify({ thread_ids: threadIds }) }),
  updateFeedback: (threadId: string, patch: { status?: FeedbackStatus; category?: FeedbackCategory; priority?: FeedbackPriority }) => request<FeedbackThread>(`/developer/feedback/${encodeURIComponent(threadId)}`, { method: "PATCH", body: JSON.stringify(patch) }),
  replyFeedback: (threadId: string, body: string) => request<{ thread_id: string; message: FeedbackThread["messages"][number] }>(`/developer/feedback/${encodeURIComponent(threadId)}/reply`, { method: "POST", body: JSON.stringify({ body }) }),
  deleteFeedback: (threadId: string) => request<void>(`/developer/feedback/${encodeURIComponent(threadId)}`, { method: "DELETE" }),
  deleteFeedbackThreads: (threadIds: string[]) => request<{ ok: boolean; deleted: number }>("/developer/feedback/bulk-delete", { method: "POST", body: JSON.stringify({ thread_ids: threadIds }) }),
  getUserQuota: (userId: string) => request<{ quota: QuotaSnapshot; policy: QuotaPolicyExplanation | null }>(`/developer/quota/users/${encodeURIComponent(userId)}`),
  getDeveloperSnapshot: () => request<DeveloperSnapshot>("/developer/snapshot"),
  getDeveloperHealth: () => request<DeveloperRuntimeHealth>("/developer/health"),
  listQuotaPolicies: (code?: string) => request<{ items: QuotaPolicy[] }>(`/developer/quota/policies${code ? `?code=${encodeURIComponent(code)}` : ""}`),
  listQuotaPricingRules: (pricingKey?: string) => request<{ items: QuotaPricingRule[] }>(`/developer/quota/pricing-rules${pricingKey ? `?pricing_key=${encodeURIComponent(pricingKey)}` : ""}`),
  getQuotaPricingRule: (pricingRuleId: string) => request<QuotaPricingRule>(`/developer/quota/pricing-rules/${encodeURIComponent(pricingRuleId)}`),
  createQuotaPricingRule: (input: Omit<QuotaPricingRule, "pricing_rule_id" | "status" | "created_by" | "created_at">) => request<QuotaPricingRule>("/developer/quota/pricing-rules", { method: "POST", body: JSON.stringify(input) }),
  retireQuotaPricingRule: (pricingRuleId: string) => request<QuotaPricingRule>(`/developer/quota/pricing-rules/${encodeURIComponent(pricingRuleId)}`, { method: "DELETE" }),
  getQuotaPolicy: (policyId: string) => request<QuotaPolicy>(`/developer/quota/policies/${encodeURIComponent(policyId)}`),
  createQuotaPolicy: (input: Omit<QuotaPolicy, "policy_id" | "created_by" | "created_at" | "updated_at">) => request<QuotaPolicy>("/developer/quota/policies", { method: "POST", body: JSON.stringify(input) }),
  updateQuotaPolicy: (policyId: string, input: QuotaPolicyUpdateInput) => request<QuotaPolicy>(`/developer/quota/policies/${encodeURIComponent(policyId)}`, { method: "PATCH", body: JSON.stringify(input) }),
  archiveQuotaPolicy: (policyId: string) => request<QuotaPolicy>(`/developer/quota/policies/${encodeURIComponent(policyId)}/archive`, { method: "POST", body: "{}" }),
  publishQuotaPolicy: (policyId: string) => request<QuotaPolicy>(`/developer/quota/policies/${encodeURIComponent(policyId)}/publish`, { method: "POST", body: "{}" }),
  listQuotaBindings: () => request<{ items: QuotaBinding[] }>("/developer/quota/bindings"),
  getQuotaBinding: (bindingId: string) => request<QuotaBinding>(`/developer/quota/bindings/${encodeURIComponent(bindingId)}`),
  bindQuotaPolicy: (input: Omit<QuotaBinding, "binding_id" | "policy_code" | "policy_version" | "status">) => request<QuotaBinding>("/developer/quota/bindings", { method: "POST", body: JSON.stringify(input) }),
  retireQuotaBinding: (bindingId: string) => request<QuotaBinding>(`/developer/quota/bindings/${encodeURIComponent(bindingId)}`, { method: "DELETE" }),
  listQuotaGrants: (ownerType?: string, ownerId?: string) => request<{ items: QuotaGrant[] }>(`/developer/quota/grants${ownerType || ownerId ? `?${new URLSearchParams({ ...(ownerType ? { owner_type: ownerType } : {}), ...(ownerId ? { owner_id: ownerId } : {}) })}` : ""}`),
  createQuotaGrant: (input: Omit<QuotaGrant, "grant_id" | "created_by" | "created_at" | "revoked_at" | "revoked_by" | "revocation_idempotency_key" | "status">) => request<QuotaGrant>("/developer/quota/grants", { method: "POST", body: JSON.stringify(input) }),
  getQuotaGrant: (grantId: string) => request<QuotaGrant>(`/developer/quota/grants/${encodeURIComponent(grantId)}`),
  revokeQuotaGrant: (grantId: string, idempotency_key: string) => request<QuotaGrant>(`/developer/quota/grants/${encodeURIComponent(grantId)}`, { method: "DELETE", body: JSON.stringify({ idempotency_key }) }),
  listQuotaAdjustments: (ownerType?: string, ownerId?: string) => request<{ items: QuotaAdjustment[] }>(`/developer/quota/adjustments${ownerType || ownerId ? `?${new URLSearchParams({ ...(ownerType ? { owner_type: ownerType } : {}), ...(ownerId ? { owner_id: ownerId } : {}) })}` : ""}`),
  getQuotaAdjustment: (adjustmentId: string) => request<QuotaAdjustment>(`/developer/quota/adjustments/${encodeURIComponent(adjustmentId)}`),
  listQuotaDailyRollups: (start: string, end: string, filters: { userId?: string; workspaceId?: string } = {}) => {
    const query = new URLSearchParams({ start, end });
    if (filters.userId) query.set("user_id", filters.userId);
    if (filters.workspaceId) query.set("workspace_id", filters.workspaceId);
    return request<{ items: QuotaDailyRollup[] }>(`/developer/quota/daily-rollups?${query.toString()}`);
  },
  listQuotaBilling: (status?: string, limit = 100) => request<{ items: QuotaBillingRecord[] }>(`/developer/quota/billing?limit=${limit}${status ? `&status=${encodeURIComponent(status)}` : ""}`),
  reconcileQuotaBilling: (statement: QuotaBillingStatementInput) => request<{ total: number; matched: number; discrepancies: number; unmatched: number; items: QuotaBillingRecord[] }>("/developer/quota/billing/reconcile", { method: "POST", body: JSON.stringify({ statements: [statement] }) }),
  repairQuotaBilling: (billingId: string, reason: string, idempotencyKey: string) => request<QuotaBillingRecord>(`/developer/quota/billing/${encodeURIComponent(billingId)}/repair`, { method: "POST", body: JSON.stringify({ reason, idempotency_key: idempotencyKey }) }),
  giftQuotaCredits: (input: QuotaCreditOperationInput) => request<QuotaCreditOperation>("/developer/quota/credits/gift", { method: "POST", body: JSON.stringify(input) }),
  giftQuotaRoleCredits: (input: QuotaRoleCreditOperationInput) => request<QuotaRoleCreditOperationResult>("/developer/quota/credits/gift-role", { method: "POST", body: JSON.stringify(input) }),
  resetQuotaCredits: (input: QuotaCreditOperationInput) => request<QuotaCreditOperation>("/developer/quota/credits/reset", { method: "POST", body: JSON.stringify(input) }),
  listQuotaCreditOperations: (limit = 100) => request<{ items: QuotaCreditOperation[] }>(`/developer/quota/credits?limit=${limit}`),
  listQuotaAlerts: (status?: string, limit = 100) => request<{ items: QuotaAlert[] }>(`/developer/quota/alerts?limit=${limit}${status ? `&status=${encodeURIComponent(status)}` : ""}`),
  updateQuotaAlert: (alertId: string, status: "acknowledged" | "resolved", reason: string) => request<QuotaAlert>(`/developer/quota/alerts/${encodeURIComponent(alertId)}`, { method: "PATCH", body: JSON.stringify({ status, reason }) }),
  archiveQuotaUsage: (before: string, batchSize = 10_000) => request<{ batch_id: string | null; archived_events: number; cutoff_at: string; deleted_events: number }>("/developer/quota/archive", { method: "POST", body: JSON.stringify({ before, batch_size: batchSize }) }),
  purgeQuotaUsage: (before: string, batchSize = 10_000) => request<{ purged_events: number; deleted_events: number; cutoff_at: string }>("/developer/quota/archive/purge", { method: "POST", body: JSON.stringify({ before, batch_size: batchSize }) }),
  listQuotaArchiveBatches: (limit = 100) => request<{ items: QuotaArchiveBatch[] }>(`/developer/quota/archive?limit=${limit}`),
  listQuotaBuckets: (ownerType?: string, ownerId?: string, limit = 200) => {
    const query = new URLSearchParams({ limit: String(limit) });
    if (ownerType) query.set("owner_type", ownerType);
    if (ownerId) query.set("owner_id", ownerId);
    return request<{ items: QuotaBucketCandidate[] }>(`/developer/quota/buckets?${query.toString()}`);
  },
  replayQuotaBucket: (bucketId: string) => request<QuotaBucketReplay>(`/developer/quota/buckets/${encodeURIComponent(bucketId)}/replay`),
  repairQuotaBucket: (bucketId: string, reason: string, idempotencyKey: string) => request<QuotaBucketReplay>(`/developer/quota/buckets/${encodeURIComponent(bucketId)}/repair`, { method: "POST", body: JSON.stringify({ reason, idempotency_key: idempotencyKey }) }),
  createQuotaAdjustment: (input: Omit<QuotaAdjustment, "adjustment_id" | "actor_user_id" | "created_at">) => request<QuotaAdjustment>("/developer/quota/adjustments", { method: "POST", body: JSON.stringify(input) }),
  updateToolPolicies: (policies: Record<string, unknown>) =>
    request<Record<string, unknown>>("/developer/tools/policies", { method: "PUT", body: JSON.stringify({ policies }) }),
  updateCustomTools: (custom: Record<string, unknown>) => request<{ restart_required: boolean; reason: string }>("/developer/tools/custom", { method: "PUT", body: JSON.stringify({ custom }) }),
  updateModelPresets: (presets: Record<string, unknown>) => request<Record<string, unknown>>("/developer/models/presets", { method: "PUT", body: JSON.stringify({ presets }) }),
  saveMcp: (name: string, config: Record<string, unknown>) =>
    request<Record<string, unknown>>(`/developer/mcp/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ config }) }),
  testMcp: (name: string, config: Record<string, unknown>) =>
    request<{ ok: boolean; server: string; tools: string[] }>(`/developer/mcp/${encodeURIComponent(name)}/test`, { method: "POST", body: JSON.stringify({ config }) }),
  deleteMcp: (name: string) => request<void>(`/developer/mcp/${encodeURIComponent(name)}`, { method: "DELETE" }),
  getSkill: (name: string) => request<{ name: string; content: string }>(`/developer/skills/${encodeURIComponent(name)}`),
  saveSkill: (name: string, content: string) => request<Record<string, unknown>>(`/developer/skills/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ content }) }),
  deleteSkill: (name: string) => request<void>(`/developer/skills/${encodeURIComponent(name)}`, { method: "DELETE" }),
  saveWorkerProfile: (name: string, profile: Record<string, unknown>) => request<Record<string, unknown>>(`/developer/worker-profiles/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ profile }) }),
  deleteWorkerProfile: (name: string) => request<void>(`/developer/worker-profiles/${encodeURIComponent(name)}`, { method: "DELETE" }),
  saveModelProvider: (name: string, config: Record<string, unknown>) =>
    request<Record<string, unknown>>(`/developer/models/providers/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ config }) }),
  saveModelPreset: (name: string, config: Record<string, unknown>) =>
    request<Record<string, unknown>>(`/developer/models/presets/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ config }) }),
  saveModelRoute: (name: string, config: Record<string, unknown>) =>
    request<Record<string, unknown>>(`/developer/models/routes/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ config }) }),
  saveModelProfile: (name: string, config: Record<string, unknown>) =>
    request<Record<string, unknown>>(`/developer/models/profiles/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({ config }) }),
  listReleaseNotes: () => request<{ items: ReleaseNoteEntry[] }>("/developer/release-notes"),
  createReleaseNote: (note: Omit<ReleaseNoteEntry, "id">) =>
    request<ReleaseNoteEntry>("/developer/release-notes", { method: "POST", body: JSON.stringify(note) }),
  updateReleaseNote: (noteId: string, note: Omit<ReleaseNoteEntry, "id">) =>
    request<ReleaseNoteEntry>(`/developer/release-notes/${encodeURIComponent(noteId)}`, { method: "PUT", body: JSON.stringify(note) }),
  deleteReleaseNote: (noteId: string) => request<void>(`/developer/release-notes/${encodeURIComponent(noteId)}`, { method: "DELETE" }),
  listPublishedReleaseNotes: () => request<{ items: ReleaseNoteEntry[] }>("/learning/release-notes"),
  getUnreadReleaseNote: () => request<{ item: ReleaseNoteEntry | null }>("/learning/release-notes/unread"),
  markReleaseNoteRead: (noteId: string) => request<{ ok: boolean }>(`/learning/release-notes/${encodeURIComponent(noteId)}/read`, { method: "POST" }),
  getTeacherQuestionActivity: (params: URLSearchParams, signal?: AbortSignal) =>
    request<TeacherQuestionActivity>(`/teacher/questions?${params}`, { signal }),
  getTeacherOverview: (workspaceId = "default", days = 30, classroomId = "") =>
    request<TeacherOverview>(`/teacher/overview?workspace_id=${encodeURIComponent(workspaceId)}&days=${days}${classroomId ? `&classroom_id=${encodeURIComponent(classroomId)}` : ""}`),
  generateTeacherAIAnalysis: (workspaceId: string, body: { question_start_date?: string; question_end_date?: string; question_search?: string; classroom_id?: string; course_id: string; content_scope: string; start_date?: string; end_date?: string; period_days?: number; force_refresh?: boolean }) =>
    request<TeacherAIAnalysisResult>("/teacher/reports/ai-analysis", { method: "POST", body: JSON.stringify({ workspace_id: workspaceId, ...body }) }),
  updateTeachingGoals: (workspaceId: string, goals: Omit<TeachingGoals, "workspace_id">) =>
    request<{ goals: TeachingGoals; revision: number; updated_at: string }>(`/teacher/goals/${encodeURIComponent(workspaceId)}`, {
      method: "PUT",
      body: JSON.stringify(goals),
    }),
  updateTeacherAnalysisAnnotations: (workspaceId: string, annotations: Omit<TeacherAnalysisAnnotations, "workspace_id">) =>
    request<{ annotations: TeacherAnalysisAnnotations; revision: number; updated_at: string }>(`/teacher/analysis-annotations/${encodeURIComponent(workspaceId)}`, {
      method: "PUT",
      body: JSON.stringify(annotations),
    }),
  getTeacherCatalog: (workspaceId = "default") => request<{ catalog: TeacherCatalog }>(`/teacher/catalog/${encodeURIComponent(workspaceId)}`),
  updateTeacherCatalog: (workspaceId: string, catalog: Omit<TeacherCatalog, "workspace_id">) => request<{ catalog: TeacherCatalog }>(`/teacher/catalog/${encodeURIComponent(workspaceId)}`, { method: "PUT", body: JSON.stringify(catalog) }),
  saveExerciseBlueprint: (workspaceId: string, blueprint: TeacherCatalog["exercise_blueprints"][number]) => request<{ catalog: TeacherCatalog }>(`/teacher/catalog/${encodeURIComponent(workspaceId)}/exercise-blueprints/${encodeURIComponent(blueprint.id)}`, { method: "PUT", body: JSON.stringify(blueprint) }),
  saveReviewBlueprint: (workspaceId: string, blueprint: TeacherCatalog["review_blueprints"][number]) => request<{ catalog: TeacherCatalog }>(`/teacher/catalog/${encodeURIComponent(workspaceId)}/review-blueprints/${encodeURIComponent(blueprint.id)}`, { method: "PUT", body: JSON.stringify(blueprint) }),
  saveGuidedBlueprint: (workspaceId: string, blueprint: TeacherCatalog["guided_blueprints"][number]) => request<{ catalog: TeacherCatalog }>(`/teacher/catalog/${encodeURIComponent(workspaceId)}/guided-blueprints/${encodeURIComponent(blueprint.id)}`, { method: "PUT", body: JSON.stringify(blueprint) }),
  deleteBlueprint: (workspaceId: string, kind: "exercise" | "review", blueprintId: string) => request<void>(`/teacher/catalog/${encodeURIComponent(workspaceId)}/${kind}-blueprints/${encodeURIComponent(blueprintId)}`, { method: "DELETE" }),
  getLearningCatalog: (workspaceId = "default") => request<{ catalog: TeacherCatalog }>(`/learning/catalog/${encodeURIComponent(workspaceId)}`),
  getWhiteboardLibrary: () => request<{ items: WhiteboardLibraryItem[] }>("/whiteboard/library"),
  createWhiteboardLibraryItem: (name: string, elements: unknown[]) => request<{ item: WhiteboardLibraryItem }>("/whiteboard/library", { method: "POST", body: JSON.stringify({ name, elements }) }),
  renameWhiteboardLibraryItem: (itemId: string, name: string) => request<{ item: WhiteboardLibraryItem }>(`/whiteboard/library/${encodeURIComponent(itemId)}`, { method: "PATCH", body: JSON.stringify({ name }) }),
  deleteWhiteboardLibraryItem: (itemId: string) => request<void>(`/whiteboard/library/${encodeURIComponent(itemId)}`, { method: "DELETE" }),
  getTeacherBookNavigation: (workspaceId = "default") => request<{ workspace_id: string; items: TeacherBookNavigationItem[] }>(`/teacher/book/${encodeURIComponent(workspaceId)}/navigation`),
  getTeacherBookPage: (workspaceId: string, knowledgePointId: string) => request<{ page: TeacherBookPage }>(`/teacher/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}`),
  getTeacherBookFiles: (workspaceId: string, knowledgePointId: string) => request<{ items: TeacherBookFile[] }>(`/teacher/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}/files`),
  uploadTeacherBookFile: (workspaceId: string, knowledgePointId: string, file: File, displayName?: string) => {
    const form = new FormData();
    form.append("file", file);
    if (displayName) form.append("display_name", displayName);
    return request<{ file: TeacherBookFile }>(`/teacher/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}/files`, { method: "POST", body: form });
  },
  updateTeacherBookFile: (workspaceId: string, knowledgePointId: string, fileId: string, displayName: string) => request<{ file: TeacherBookFile }>(`/teacher/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}/files/${encodeURIComponent(fileId)}`, { method: "PATCH", body: JSON.stringify({ display_name: displayName }) }),
  replaceTeacherBookFileContent: (workspaceId: string, knowledgePointId: string, fileId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<{ file: TeacherBookFile }>(`/teacher/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}/files/${encodeURIComponent(fileId)}/content`, { method: "PUT", body: form });
  },
  deleteTeacherBookFile: (workspaceId: string, knowledgePointId: string, fileId: string) => request<void>(`/teacher/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}/files/${encodeURIComponent(fileId)}`, { method: "DELETE" }),
  updateTeacherBookPage: (workspaceId: string, knowledgePointId: string, content_markdown: string, expected_revision: number, assets: TeacherBookAssetInput[] = []) => request<{ page: TeacherBookPage; warnings: string[] }>(`/teacher/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}`, { method: "PUT", body: JSON.stringify({ content_markdown, expected_revision, assets }) }),
  publishTeacherBookPage: (workspaceId: string, knowledgePointId: string, expected_revision: number) => request<{ page: TeacherBookPage }>(`/teacher/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}/publish`, { method: "POST", body: JSON.stringify({ expected_revision }) }),
  previewTeacherBookImport: (workspaceId: string, file_name: string, content_markdown: string) => request<TeacherBookImportPreview>(`/teacher/book/${encodeURIComponent(workspaceId)}/imports/preview`, { method: "POST", body: JSON.stringify({ file_name, content_markdown }) }),
  applyTeacherBookImport: (workspaceId: string, knowledgePointId: string, file_name: string, content_markdown: string, expected_revision: number, assets: TeacherBookAssetInput[] = []) => request<{ page: TeacherBookPage }>(`/teacher/book/${encodeURIComponent(workspaceId)}/imports/apply`, { method: "POST", body: JSON.stringify({ knowledge_point_id: knowledgePointId, file_name, content_markdown, expected_revision, assets }) }),
  previewTeacherBookArchiveImport: (workspaceId: string, file_name: string, archive_base64: string) => request<TeacherBookArchiveImportPreview>(`/teacher/book/${encodeURIComponent(workspaceId)}/imports/archive/preview`, { method: "POST", body: JSON.stringify({ file_name, archive_base64 }) }),
  applyTeacherBookArchiveImport: (workspaceId: string, file_name: string, archive_base64: string, expected_revisions: Record<string, number>) => request<{ pages: TeacherBookPage[]; asset_paths: string[]; applied_count: number }>(`/teacher/book/${encodeURIComponent(workspaceId)}/imports/archive/apply`, { method: "POST", body: JSON.stringify({ file_name, archive_base64, expected_revisions }) }),
  getTeacherBookDistributeTargets: (workspaceId = "default") => request<DistributeTeacherBookTargetsResponse>(`/teacher/book/${encodeURIComponent(workspaceId)}/distribute/targets`),
  distributeTeacherBook: (workspaceId: string, payload: DistributeTeacherBookRequest) => request<DistributeTeacherBookResponse>(`/teacher/book/${encodeURIComponent(workspaceId)}/distribute`, { method: "POST", body: JSON.stringify(payload) }),
  getLearningBookNavigation: (workspaceId = "default") => request<{ workspace_id: string; items: LearningBookNavigationItem[] }>(`/learning/book/${encodeURIComponent(workspaceId)}/navigation`),
  getLearningBookPage: (workspaceId: string, knowledgePointId: string) => request<{ page: LearningBookPage }>(`/learning/book/${encodeURIComponent(workspaceId)}/pages/${encodeURIComponent(knowledgePointId)}`),
  getTeacherResource: (resource: "courses" | "prompts" | "reports", workspaceId = "default") =>
    request<{ items: unknown[]; status: string }>(`/teacher/${resource}?workspace_id=${encodeURIComponent(workspaceId)}`),

  // ---- Admin module (用户) ----
  listUsers: (offset = 0, limit = 12, status?: string, keyword?: string, includeDeleted = false) =>
    request<UserListResponse>(
      `/users?offset=${offset}&limit=${limit}${status ? `&status=${encodeURIComponent(status)}` : ""}${keyword ? `&keyword=${encodeURIComponent(keyword)}` : ""}${includeDeleted ? "&include_deleted=true" : ""}`,
    ),
  createUser: (input: { username: string; display_name: string; password: string; role_codes?: string[] }) =>
    request<UserListResponse["users"][number]>("/users", { method: "POST", body: JSON.stringify(input) }),
  updateUser: (userId: string, input: { display_name?: string; identity_id?: string; status?: "active" | "disabled" | "locked" }) =>
    request<UserListResponse["users"][number]>(`/users/${encodeURIComponent(userId)}`, { method: "PATCH", body: JSON.stringify(input) }),
  disableUser: (userId: string) =>
    request<void>(`/users/${encodeURIComponent(userId)}/disable`, { method: "POST" }),
  enableUser: (userId: string) =>
    request<void>(`/users/${encodeURIComponent(userId)}/enable`, { method: "POST" }),
  restoreUser: (userId: string) =>
    request<UserListResponse["users"][number]>(`/users/${encodeURIComponent(userId)}/restore`, { method: "POST", body: "{}" }),
  deleteUser: (userId: string) =>
    request<void>(`/users/${encodeURIComponent(userId)}`, { method: "DELETE" }),
  hardDeleteUser: (userId: string) =>
    request<void>(`/users/${encodeURIComponent(userId)}/permanent`, { method: "DELETE" }),
  revokeUserSessions: (userId: string) =>
    request<void>(`/users/${encodeURIComponent(userId)}/sessions/revoke`, { method: "POST", body: "{}" }),
  resetUserPassword: (userId: string, new_password: string) =>
    request<void>(`/users/${encodeURIComponent(userId)}/password`, { method: "POST", body: JSON.stringify({ new_password }) }),
  getUserRoles: (userId: string) => request<{ user_id: string; role_codes: string[] }>(`/users/${encodeURIComponent(userId)}/roles`),
  replaceUserRoles: (userId: string, role_codes: string[]) =>
    request<{ user_id: string; role_codes: string[] }>(`/users/${encodeURIComponent(userId)}/roles`, { method: "PUT", body: JSON.stringify({ role_codes }) }),
  listRoles: () => request<{ items: RbacRole[] }>("/roles"),
  listPermissions: () => request<{ items: RbacPermission[] }>("/permissions"),
  listRolePermissions: (roleCode: string) => request<{ role_code: string; permissions: Record<string, string[]> }>(`/system/roles/${encodeURIComponent(roleCode)}/permissions`),
  replaceRolePermissions: (roleCode: string, permission_codes: string[], scopes: Record<string, string[]>) =>
    request<void>(`/system/roles/${encodeURIComponent(roleCode)}/permissions`, { method: "PUT", body: JSON.stringify({ permission_codes, scopes }) }),
  listVisibleMenus: () => request<{ items: SystemMenu[] }>("/system/menus/visible"),
  listAuthorizationAudit: (params?: { limit?: number; offset?: number; actorUserId?: string; decision?: string; reasonCode?: string }) => {
    const query = new URLSearchParams();
    if (params?.limit != null) query.set("limit", String(params.limit));
    if (params?.offset != null) query.set("offset", String(params.offset));
    if (params?.actorUserId) query.set("actor_user_id", params.actorUserId);
    if (params?.decision) query.set("decision", params.decision);
    if (params?.reasonCode) query.set("reason_code", params.reasonCode);
    const suffix = query.size > 0 ? `?${query.toString()}` : "";
    return request<AuthorizationAuditListResponse>(`/audit/authorization${suffix}`);
  },
  getAuthorizationAuditStats: (days = 30) => request<AuthorizationAuditSummary>(`/audit/authorization/stats?days=${days}`),
  listWorkspaces: () => request<{ workspaces: Workspace[]; total: number }>("/workspaces"),
  listWorkspaceMembers: (workspaceId: string) =>
    request<WorkspaceMember[]>(`/workspaces/${encodeURIComponent(workspaceId)}/members`),
  listClassrooms: () => request<{ items: ClassroomSummary[] }>("/classrooms"),
  createClassroom: (input: { workspace_id: string; name: string }) =>
    request<ClassroomCreatedResponse>("/classrooms", { method: "POST", body: JSON.stringify(input) }),
  getClassroomJoinCode: (classroomId: string) =>
    request<ClassroomJoinCodeResponse>(`/classrooms/${encodeURIComponent(classroomId)}/join-code`),
  listJoinRequests: (classroomId: string) =>
    request<JoinRequestListResponse>(`/classrooms/${encodeURIComponent(classroomId)}/join-requests`),
  listClassroomMembers: (classroomId: string) =>
     request<{
      items: Array<{
        user_id: string;
        username: string;
        display_name: string;
        member_role: string;
        status: string;
        joined_at?: string;
      }>;
    }>(`/classrooms/${encodeURIComponent(classroomId)}/members`),
  removeClassroomMember: (classroomId: string, userId: string) =>
    request<void>(`/classrooms/${encodeURIComponent(classroomId)}/members/${encodeURIComponent(userId)}`, {
      method: "PUT",
      body: JSON.stringify({ member_role: "student", status: "disabled" }),
    }),
  approveJoinRequest: (classroomId: string, requestId: string) =>
    request<JoinRequest>(
      `/classrooms/${encodeURIComponent(classroomId)}/join-requests/${encodeURIComponent(requestId)}/approve`,
      { method: "POST", body: "{}" },
    ),
  rejectJoinRequest: (classroomId: string, requestId: string) =>
    request<JoinRequest>(
      `/classrooms/${encodeURIComponent(classroomId)}/join-requests/${encodeURIComponent(requestId)}/reject`,
      { method: "POST" },
    ),
  submitClassroomJoinRequest: (input: { join_code: string; student_number?: string }) =>
    request<JoinRequest>("/classrooms/join-requests", { method: "POST", body: JSON.stringify(input) }),
  listMyClassrooms: () => request<{ items: ClassroomSummary[] }>("/classrooms/my-memberships"),
  listMyJoinRequests: () =>
    request<JoinRequestListResponse>("/classrooms/my-join-requests"),
  // ---------------------------------------------------------------------------
  // Registration (public)
  // ---------------------------------------------------------------------------
  getCaptcha: () =>
    request<{ captcha_id: string; image: string }>("/auth/captcha"),
  register: (data: { email: string; email_code: string; password: string; display_name?: string; captcha_id: string; captcha_code: string }) =>
    request<{ message: string; user_id: string; username: string; display_name: string; roles: string[] }>("/auth/register", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  sendEmailCode: (email: string, captchaId: string, captchaCode: string) =>
    request<{ message: string; expires_in?: number; resend_after?: number }>("/auth/email/send", {
      method: "POST",
      body: JSON.stringify({ email, captcha_id: captchaId, captcha_code: captchaCode }),
    }),

  // ---------------------------------------------------------------------------
  // Self-service profile (当前用户)
  // ---------------------------------------------------------------------------
  getCurrentUser: () => request<UserProfile>("/users/me"),
  updateProfile: (data: { display_name: string }) =>
    request<UserProfile>("/users/me", {
      method: "PATCH",
      body: JSON.stringify(data),
    }),
  changePassword: (data: { current_password: string; new_password: string }) =>
    request<void>("/users/me/password", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  deleteAccount: (password: string) =>
    request<void>("/users/me", { method: "DELETE", body: JSON.stringify({ password }) }, true, { ignoreAuthExpired: true }),
  verifyPassword: (password: string) =>
    request<void>("/users/me/password/verify", { method: "POST", body: JSON.stringify({ password }) }, true, { ignoreAuthExpired: true }),
};
