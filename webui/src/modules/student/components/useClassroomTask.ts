import { useEffect, useRef, useState } from "react";
import { api, type ClassroomTask } from "@/platform/http/api";

const labels: Record<ClassroomTask["status"], string> = {
  queued: "等待资源", preparing: "准备环境", running: "执行中", collecting: "整理结果",
  recovering: "恢复任务", cancelling: "正在取消", completed: "执行完成", failed: "执行失败",
  cancelled: "已取消", expired: "等待超时", timed_out: "执行超时",
};
const terminal = new Set<ClassroomTask["status"]>(["completed", "failed", "cancelled", "expired", "timed_out"]);

function storedTask(key: string | null) {
  try { return key ? sessionStorage.getItem(key) : null; } catch { return null; }
}

function storeTask(key: string | null, taskId: string | null) {
  if (!key) return;
  try {
    if (taskId) sessionStorage.setItem(key, taskId);
    else sessionStorage.removeItem(key);
  } catch {
    // The current page can still track submissions with browser storage disabled.
  }
}

function errorStatus(error: unknown) {
  return typeof error === "object" && error && "status" in error ? Number(error.status) : 0;
}

async function snapshotFiles(files: File[]) {
  if (files.length > 16 || files.reduce((size, file) => size + file.size, 0) > 1048576) {
    throw new Error("最多选择 16 个文件，合计不得超过 1 MiB。");
  }
  return Promise.all(files.map(async (file) => {
    const bytes = new Uint8Array(await file.arrayBuffer());
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    const sha256 = Array.from(digest, (n) => n.toString(16).padStart(2, "0")).join("");
    let binary = "";
    for (let i = 0; i < bytes.length; i += 8192) binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
    return { path: file.name, sha256, content_b64: btoa(binary) };
  }));
}

export function useClassroomTask(userId: string | null, workspaceId?: string, connected = false) {
  // Local socket notifications may miss changes committed by another Web replica.
  const pollInterval = connected ? 2_000 : 400;
  const storageKey = userId ? `nova.classroom.task.${JSON.stringify([userId, workspaceId])}` : null;
  const [taskId, setTaskId] = useState(() => storedTask(storageKey));
  const [task, setTask] = useState<ClassroomTask | null>(null);
  const [mode, setMode] = useState<"checking" | "kernel" | "classroom" | "error">(userId ? "checking" : "kernel");
  const [accepting, setAccepting] = useState(false);
  const [modeAttempt, setModeAttempt] = useState(0);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const pending = useRef(false);
  const cancelPending = useRef<string | null>(null);
  const [submitted, setSubmitted] = useState<{ source: string; at: number } | null>(null);
  const [files, setFiles] = useState<File[]>([]);
  const retry = useRef<{ source: string; key: string } | null>(null);
  const mounted = useRef(false);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (!userId) return;
    let active = true;
    void api.getClassroomMode().then((config) => {
      if (!active) return;
      setAccepting(config.accepting_tasks);
      setMode(config.enabled ? "classroom" : "kernel");
    }).catch(() => {
      if (active) setMode("error");
    });
    return () => { active = false; };
  }, [userId, modeAttempt]);

  const finished = task !== null && terminal.has(task.status);
  useEffect(() => {
    if (!taskId || finished) return;
    let active = true;
    let timer: number | undefined;
    let inFlight: AbortController | null = null;
    let refreshPending = false;
    let delay = pollInterval;
    const poll = async () => {
      if (!active) return;
      if (inFlight) {
        refreshPending = true;
        return;
      }
      window.clearTimeout(timer);
      const controller = new AbortController();
      inFlight = controller;
      timer = window.setTimeout(() => controller.abort(), 5_000);
      refreshPending = false;
      try {
        const view = await api.getClassroomTask(taskId, controller.signal);
        if (!active) return;
        setTask((current) => {
          if (current?.task_id === view.task_id && (
            terminal.has(current.status) || (current.status === "cancelling" && !terminal.has(view.status)) ||
            (current.status === view.status && current.stdout === view.stdout &&
              current.stderr === view.stderr && current.output_truncated === view.output_truncated)
          )) return current;
          return view;
        });
        setError("");
        delay = pollInterval;
        if (terminal.has(view.status)) {
          active = false;
          return;
        }
      } catch (cause) {
        if (!active) return;
        if ([401, 403, 404].includes(errorStatus(cause))) {
          active = false;
          storeTask(storageKey, null);
          setTaskId(null);
          setTask(null);
          setSubmitted(null);
          setError("当前无法读取此任务。");
          return;
        }
        setError("任务状态连接中断，正在重试。");
        delay = Math.min(delay * 2, 5_000);
      } finally {
        window.clearTimeout(timer);
        inFlight = null;
      }
      // A change during a GET needs just one trailing refresh.
      if (refreshPending && delay === pollInterval) void poll();
      else timer = window.setTimeout(poll, delay);
    };
    const refresh = (event: Event) => {
      if (event.type === "classroom.task.updated" && (
        delay > pollInterval || (event as CustomEvent<string>).detail !== taskId
      )) return;
      void poll();
    };
    window.addEventListener("classroom.task.updated", refresh);
    window.addEventListener("classroom.task.refresh", refresh);
    void poll();
    return () => {
      active = false;
      inFlight?.abort();
      window.removeEventListener("classroom.task.updated", refresh);
      window.removeEventListener("classroom.task.refresh", refresh);
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [taskId, finished, storageKey, pollInterval]);

  const busy = submitting || Boolean(taskId && !finished);

  async function run(source: string) {
    if (mode !== "classroom" || !accepting || pending.current || busy || !source.trim()) return;
    pending.current = true;
    cancelPending.current = null;
    setCancelling(false);
    setTask(null);
    setTaskId(null);
    setSubmitted({ source, at: performance.now() });
    setSubmitting(true);
    setError("");
    try {
      const inputs = await snapshotFiles(files);
      const fingerprint = JSON.stringify([source, inputs.map(({ path, sha256 }) => [path, sha256])]);
      if (retry.current?.source !== fingerprint) retry.current = { source: fingerprint, key: crypto.randomUUID() };
      const view = inputs.length
        ? await api.submitClassroomTask(source, retry.current.key, inputs)
        : await api.submitClassroomTask(source, retry.current.key);
      storeTask(storageKey, view.task_id);
      retry.current = null;
      if (mounted.current) {
        setTask(view);
        setTaskId(view.task_id);
      }
    } catch (cause) {
      if (mounted.current) {
        setSubmitted(null);
        setError(cause instanceof Error ? cause.message : "课堂任务提交失败。");
      }
    } finally {
      pending.current = false;
      if (mounted.current) setSubmitting(false);
    }
  }

  async function cancel() {
    if (!taskId || finished || cancelPending.current || task?.status === "cancelling") return;
    cancelPending.current = taskId;
    setCancelling(true);
    try {
      const view = await api.cancelClassroomTask(taskId);
      if (mounted.current && cancelPending.current === taskId) {
        setTask((current) => {
          if (current && (current.task_id !== taskId || terminal.has(current.status))) return current;
          return view;
        });
      }
    } catch {
      if (mounted.current && cancelPending.current === taskId) setError("取消请求失败，请重试。");
    } finally {
      if (cancelPending.current === taskId) {
        cancelPending.current = null;
        if (mounted.current) setCancelling(false);
      }
    }
  }

  function retryMode() {
    setModeAttempt((value) => value + 1);
  }

  return {
    mode, accepting, busy, error, run, cancel, retryMode, setFiles,
    task, submitted,
    active: Boolean(taskId && !finished),
    canCancel: Boolean(taskId && !finished && !cancelling && task?.status !== "cancelling"),
    label: submitting ? "正在提交" : cancelling && !finished ? "正在取消"
      : task ? labels[task.status] : taskId ? "正在恢复任务状态" : "",
  };
}
