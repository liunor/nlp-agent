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

export function useClassroomTask(userId: string | null, workspaceId?: string) {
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
  const cancelPending = useRef(false);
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
    let delay = 400;
    const poll = async () => {
      try {
        const view = await api.getClassroomTask(taskId);
        if (!active) return;
        setTask((current) => {
          if (current?.task_id === view.task_id && (
            terminal.has(current.status) || (current.status === "cancelling" && !terminal.has(view.status))
          )) return current;
          return view;
        });
        setError("");
        delay = 400;
        if (terminal.has(view.status)) return;
      } catch (cause) {
        if (!active) return;
        if ([401, 403, 404].includes(errorStatus(cause))) {
          storeTask(storageKey, null);
          setTaskId(null);
          setTask(null);
          setError("当前无法读取此任务。");
          return;
        }
        setError("任务状态连接中断，正在重试。");
        delay = Math.min(delay * 2, 5_000);
      }
      timer = window.setTimeout(poll, delay);
    };
    void poll();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [taskId, finished, storageKey]);

  const busy = submitting || Boolean(taskId && !finished);

  async function run(source: string) {
    if (mode !== "classroom" || !accepting || pending.current || busy || !source.trim()) return;
    pending.current = true;
    setSubmitting(true);
    setError("");
    try {
      if (retry.current?.source !== source) retry.current = { source, key: crypto.randomUUID() };
      const view = await api.submitClassroomTask(source, retry.current.key);
      storeTask(storageKey, view.task_id);
      retry.current = null;
      if (mounted.current) {
        setTask(view);
        setTaskId(view.task_id);
      }
    } catch (cause) {
      if (mounted.current) setError(cause instanceof Error ? cause.message : "课堂任务提交失败。");
    } finally {
      pending.current = false;
      if (mounted.current) setSubmitting(false);
    }
  }

  async function cancel() {
    if (!taskId || finished || cancelPending.current) return;
    cancelPending.current = true;
    setCancelling(true);
    try {
      const view = await api.cancelClassroomTask(taskId);
      if (mounted.current) {
        setTask((current) => {
          if (current && (current.task_id !== taskId || terminal.has(current.status))) return current;
          return view;
        });
      }
    } catch {
      if (mounted.current) setError("取消请求失败，请重试。");
    } finally {
      cancelPending.current = false;
      if (mounted.current) setCancelling(false);
    }
  }

  function retryMode() {
    setModeAttempt((value) => value + 1);
  }

  return {
    mode, accepting, busy, error, run, cancel, retryMode,
    task,
    active: Boolean(taskId && !finished),
    canCancel: Boolean(taskId && !finished && !cancelling && task?.status !== "cancelling"),
    label: task ? labels[task.status] : submitting ? "正在提交" : taskId ? "正在恢复任务状态" : "",
  };
}
