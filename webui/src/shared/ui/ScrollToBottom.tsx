import { ArrowDown } from "lucide-react";

interface ScrollToBottomProps {
  isVisible: boolean;
  onClick: () => void;
}

export function ScrollToBottom({ isVisible, onClick }: ScrollToBottomProps) {
  if (!isVisible) return null;
  return (
    <div className="relative h-0">
      <button
        type="button"
        aria-label="回到底部"
        title="回到底部"
        onClick={onClick}
        className="absolute bottom-3 left-1/2 -translate-x-1/2 z-10 flex items-center justify-center w-10 h-10
          bg-[var(--bg)] text-[var(--fg)] hover:bg-[var(--muted-bg)] border border-[var(--border)] rounded-full shadow-md"
      >
        <ArrowDown size={18} aria-hidden="true" />
      </button>
    </div>
  );
}
