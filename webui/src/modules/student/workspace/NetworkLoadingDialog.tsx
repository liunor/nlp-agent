import * as Dialog from "@radix-ui/react-dialog";
import { LoaderCircle, WifiOff, X } from "lucide-react";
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
        <Dialog.Overlay className="file-picker-overlay" />
        <Dialog.Content className="file-picker-dialog storage-name-dialog" aria-describedby={undefined}>
          <header>
            <span className="storage-name-icon" aria-hidden="true">
              {unavailable ? <WifiOff size={22} /> : <LoaderCircle size={22} className="animate-spin motion-reduce:animate-none" />}
            </span>
            <div><Dialog.Title aria-live="polite">{unavailable ? "暂时无法连接" : "网络正在加载…"}</Dialog.Title></div>
            <Dialog.Close aria-label="关闭"><X size={18} /></Dialog.Close>
          </header>
          {unavailable && (
            <footer>
              <button className="storage-name-confirm" type="button" onClick={() => {
                setUnavailable(false);
                setAttempt((current) => current + 1);
              }}>重新检测</button>
            </footer>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
