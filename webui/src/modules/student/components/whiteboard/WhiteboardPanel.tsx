import { WhiteboardFileActions, type WhiteboardOpenFileRequest } from "./WhiteboardFileActions";
import { useCallback, useEffect, useRef, useState } from "react";

import { ExcalidrawAdapter, type ExcalidrawSceneChange, type WhiteboardLibraryLoadError } from "./ExcalidrawAdapter";
import {
  readWhiteboardScene,
  serializeWhiteboardScene,
  sanitizeWhiteboardScene,
  writeWhiteboardScene,
  type StoredWhiteboardScene,
} from "./storage";

const LOCAL_SAVE_DEBOUNCE_MS = 250;

export interface WhiteboardPanelProps {
  userId: string | null;
  canManageLibrary?: boolean;
  allowLocalFiles?: boolean;
  workspaceId?: string;
  onFileSceneLoaded?: () => void;
  onFileRequestConsumed?: (requestId:string) => void;
  openFileRequest?: WhiteboardOpenFileRequest | null;
  presentRequest?: { requestId: string; assetId: string; elements: unknown[]; name: string } | null;
  /** Exposes the structured scene to page-level business actions. */
  onSceneChange?: (scene: StoredWhiteboardScene) => void;
}

/**
 * File-space actions are available to every authenticated role. Browser scene
 * persistence and native file actions are reserved for local editing roles.
 */
export function WhiteboardPanel({ userId, canManageLibrary = false, allowLocalFiles = canManageLibrary, workspaceId, openFileRequest, onFileRequestConsumed, onFileSceneLoaded, presentRequest, onSceneChange }: WhiteboardPanelProps) {
  if (!userId) {
    return <div className="whiteboard-shell whiteboard-auth-required" role="status">请登录后使用白板。</div>;
  }

  return <AuthenticatedWhiteboardPanel key={`${userId}:${workspaceId}`} userId={userId} workspaceId={workspaceId} openFileRequest={openFileRequest} onFileRequestConsumed={onFileRequestConsumed} onFileSceneLoaded={onFileSceneLoaded} allowLocalFiles={allowLocalFiles} canManageLibrary={canManageLibrary} presentRequest={presentRequest} onSceneChange={onSceneChange} />;
}

function AuthenticatedWhiteboardPanel({ userId, canManageLibrary = false, allowLocalFiles = canManageLibrary, workspaceId, openFileRequest, onFileRequestConsumed, onFileSceneLoaded, presentRequest, onSceneChange }: WhiteboardPanelProps & { userId: string }) {
  const [fileRequest, setFileRequest] = useState<{id:number;mode:"save"|"load"}|null>(null);
  const requestFile = (mode:"save"|"load") => setFileRequest(current => ({id:(current?.id??0)+1,mode}));
  const [ignoredPresentationId,setIgnoredPresentationId] = useState<string|null>(null);
  const [loadedVersion, setLoadedVersion] = useState(0);
  const [initialScene, setInitialScene] = useState<StoredWhiteboardScene | null>(() => {
    const scene = allowLocalFiles ? readWhiteboardScene(userId) : null;
    return scene ? sanitizeWhiteboardScene(scene) : null;
  });
  const latestScene = useRef<StoredWhiteboardScene | null>(initialScene);
  const saveTimer = useRef<number | null>(null);
  const [saveErrorUserId, setSaveErrorUserId] = useState<string | null>(null);
  const [libraryLoadError, setLibraryLoadError] = useState<WhiteboardLibraryLoadError | null>(null);
  const [libraryPublishError, setLibraryPublishError] = useState<string | null>(null);
  const [libraryLoadAttempt, setLibraryLoadAttempt] = useState(0);

  useEffect(() => {
    latestScene.current = initialScene;
  }, [initialScene]);

  useEffect(() => {
    if (initialScene) onSceneChange?.(initialScene);
  }, [initialScene, onSceneChange]);

  const persistLatestScene = useCallback((notify: boolean) => {
    if (!allowLocalFiles || !userId || !latestScene.current) return;
    const persisted = writeWhiteboardScene(userId, latestScene.current);
    if (notify) setSaveErrorUserId(persisted ? null : userId);
  }, [allowLocalFiles, userId]);

  useEffect(() => {
    const flushLatestScene = () => {
      if (saveTimer.current !== null) {
        window.clearTimeout(saveTimer.current);
        saveTimer.current = null;
      }
      persistLatestScene(true);
    };

    window.addEventListener("pagehide", flushLatestScene);
    return () => {
      window.removeEventListener("pagehide", flushLatestScene);
      if (saveTimer.current !== null) {
        window.clearTimeout(saveTimer.current);
        saveTimer.current = null;
      }
      persistLatestScene(false);
    };
  }, [persistLatestScene]);

  const handleChange = useCallback((
    scene: ExcalidrawSceneChange,
  ) => {
    const serializedScene = serializeWhiteboardScene(scene.elements, scene.appState, scene.files);
    latestScene.current = serializedScene;
    onSceneChange?.(serializedScene);
    if (!allowLocalFiles || !userId) return;
    if (saveTimer.current !== null) window.clearTimeout(saveTimer.current);
    saveTimer.current = window.setTimeout(() => {
      saveTimer.current = null;
      persistLatestScene(true);
    }, LOCAL_SAVE_DEBOUNCE_MS);
  }, [allowLocalFiles, onSceneChange, persistLatestScene, userId]);

  return <div className="whiteboard-shell" onKeyDownCapture={event => {
    if (!(event.ctrlKey || event.metaKey) || event.shiftKey || event.altKey) return;
    if (event.target instanceof Element && event.target.closest("input,textarea,[contenteditable=true],[role=dialog]")) return;
    const key = event.key.toLowerCase();
    if (key === "s" || key === "o") { event.preventDefault(); event.stopPropagation(); requestFile(key === "s" ? "save" : "load"); }
  }} onDropCapture={event => { if (!allowLocalFiles && event.dataTransfer.files.length) { event.preventDefault(); event.stopPropagation(); } }}>
    <WhiteboardFileActions onFileRequestConsumed={onFileRequestConsumed} openFileRequest={openFileRequest} request={fileRequest} allowLocalFiles={allowLocalFiles} workspaceId={workspaceId} getScene={() => latestScene.current} onLoad={scene => { onFileSceneLoaded?.(); setIgnoredPresentationId(presentRequest?.requestId ?? null); latestScene.current = scene; setInitialScene(scene); setLoadedVersion(value => value + 1); onSceneChange?.(scene); }} />
    <ExcalidrawAdapter
      key={`${userId}:${libraryLoadAttempt}:${loadedVersion}`}
      onSaveRequest={() => requestFile("save")}
      onLoadRequest={() => requestFile("load")}
      initialScene={initialScene}
      onChange={handleChange}
      allowLocalFiles={allowLocalFiles}
      canManageLibrary={canManageLibrary}
      presentRequest={presentRequest?.requestId === ignoredPresentationId ? null : presentRequest}
      onLibraryLoadError={setLibraryLoadError}
      onLibraryLoadReady={() => setLibraryLoadError(null)}
      onLibraryPublishError={setLibraryPublishError}
    />
    {libraryLoadError && <div className="whiteboard-library-warning" role="status">
      {libraryLoadError.clearFailed
        ? "白板素材区初始化失败，已尽力恢复，请刷新白板后重试。"
        : libraryLoadError.sharedFailed
          ? "共享素材加载失败，请点击重试。"
          : "部分教学素材加载失败，请刷新白板后重试。"}
      <button type="button" onClick={() => setLibraryLoadAttempt((attempt) => attempt + 1)}>重试</button>
    </div>}
    {libraryPublishError && <div className="whiteboard-library-warning" role="alert">{libraryPublishError}</div>}
    {userId !== null && saveErrorUserId === userId && <div className="whiteboard-save-warning" role="alert">本地保存失败，请导出白板文件备份。</div>}
  </div>;
}
