import * as Dialog from "@radix-ui/react-dialog";
import { useEffect, useState } from "react";

const CHECK_TIMEOUT_MS = 8_000;
const MIN_LOADING_MS = 800;

export function NetworkLoadingDialog({ onClose }: { onClose: () => void }) {
  const [attempt, setAttempt] = useState(0);
  const [unavailable, setUnavailable] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const startedAt = Date.now();
    let revealTimer: number | undefined;
    const deadline = window.setTimeout(() => {
      controller.abort();
      setUnavailable(true);
    }, CHECK_TIMEOUT_MS);
    const finish = (ready: boolean) => {
      if (controller.signal.aborted) return;
      window.clearTimeout(deadline);
      revealTimer = window.setTimeout(() => {
        if (ready) onClose();
        else setUnavailable(true);
      }, Math.max(0, MIN_LOADING_MS - (Date.now() - startedAt)));
    };

    void fetch("/health/ready", { cache: "no-store", signal: controller.signal })
      .then((response) => finish(response.ok), () => finish(false));
    return () => {
      controller.abort();
      window.clearTimeout(deadline);
      window.clearTimeout(revealTimer);
    };
  }, [attempt, onClose]);

  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open) onClose(); }}>
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-backdrop network-loading-backdrop" />
        <Dialog.Content className="network-loading-dialog" aria-describedby={undefined}>
          {!unavailable && <span className="boot-orbit" aria-hidden="true" />}
          <Dialog.Title>{unavailable ? "暂时无法连接" : "网络正在加载…"}</Dialog.Title>
          <div className="network-loading-actions">
            {unavailable && (
              <button className="teacher-primary-button" type="button" onClick={() => {
                setUnavailable(false);
                setAttempt((current) => current + 1);
              }}>重新检测</button>
            )}
            <Dialog.Close className="teacher-secondary-button">关闭</Dialog.Close>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
