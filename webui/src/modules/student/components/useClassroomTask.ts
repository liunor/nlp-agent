import { useEffect, useRef, useState } from "react";
import { api } from "@/platform/http/api";
import { cleanSandboxOutput } from "./sandbox-output";

const terminal = new Set(["completed", "failed", "cancelled", "expired", "timed_out"]);
const labels: Record<string, string> = {
  queued: "等待资源", preparing: "准备环境", recovering: "恢复任务", running: "执行中", completed: "完成",
  collecting: "整理结果", failed: "执行失败", cancelled: "已取消", cancelling: "正在取消", expired: "等待超时", timed_out: "执行超时",
};

export function useClassroomTask(identity: string) {
  const key = "nova.classroom.task." + identity;
  const [taskId, setTaskId] = useState(() => sessionStorage.getItem(key));
  const [status, setStatus] = useState("");
  const [output, setOutput] = useState("");
  const [error, setError] = useState("");
  const [enabled, setEnabled] = useState(false);
  const [artifacts, setArtifacts] = useState<Array<{id: string; name: string}>>([]);
  const [inputs, setInputs] = useState<Array<{file_id: string; sha256: string}>>([]);
  const pending = useRef(false);
  const retry = useRef<{ source: string; key: string } | null>(null);
  const active = useRef(true);
  const mode = useRef<ReturnType<typeof api.classroomMode> | null>(null);
  useEffect(() => {
    active.current = true;
    mode.current ??= api.classroomMode();
    void mode.current.then(value => { if (active.current) setEnabled(value.enabled); })
      .catch(() => { mode.current = null; });
    return () => { active.current = false; };
  }, []);
  useEffect(() => {
    if (!taskId) return;
    let subscribed = true;
    let timer: number;
    let cursor: string | undefined;
    const poll = async () => {
      try {
        const view = await api.getClassroomTask(taskId, cursor);
        if (!subscribed) return;
        setStatus(view.status);
        setError("");
        const text = view.events.map(event => event.payload.text ?? "").join("");
        if (text) setOutput(current => current + cleanSandboxOutput(text));
        cursor = view.events.at(-1)?.event_id ?? cursor;
        if (terminal.has(view.status)) {
          setArtifacts(view.artifacts ?? []);
          if (view.output_truncated) setOutput(current => current + "\n[输出已截断]");
          return;
        }
      } catch (cause) {
        if (!subscribed) return;
        const statusCode = (cause as { status?: number })?.status;
        if (statusCode === 404 || statusCode === 403 || statusCode === 401) {
          setError("当前身份无法查询此任务。");
          sessionStorage.removeItem(key);
          setTaskId(null);
          return;
        }
        setError("正在重连任务输出。");
      }
      if (subscribed) timer = window.setTimeout(poll, 400);
    };
    void poll();
    return () => { subscribed = false; window.clearTimeout(timer); };
  }, [taskId, key]);

  async function run(source: string, legacy: () => void) {
    if (pending.current || (taskId && !terminal.has(status))) return;
    pending.current = true;
    try {
      mode.current ??= api.classroomMode();
      const config = await mode.current;
      if (!active.current) return;
      setEnabled(config.enabled);
      if (!config.enabled) {
        legacy();
        return;
      }
      const content = JSON.stringify([source, inputs]);
      if (!retry.current || retry.current.source !== content) retry.current = { source: content, key: crypto.randomUUID() };
      const task = await api.submitClassroomTask(source, retry.current.key, inputs);
      sessionStorage.setItem(key, task.task_id);
      retry.current = null;
      if (!active.current) return;
      setOutput("");
      setArtifacts([]);
      setError("");
      setStatus(task.status);
      setTaskId(task.task_id);
    } catch (cause) {
      mode.current = null;
      if (active.current) setError(cause instanceof Error ? cause.message : "提交失败，请重试。");
    } finally {
      pending.current = false;
    }
  }
  async function cancel() {
    if (!taskId) return;
    try {
      await api.cancelClassroomTask(taskId);
    } catch {
      if (active.current) setError("取消请求失败，请重试。");
    }
  }
  return { run, cancel, inputs, setInputs, artifacts, taskId, enabled: enabled || Boolean(taskId), busy: Boolean(taskId && !terminal.has(status)),
    label: labels[status] ?? "", output, error };
}
