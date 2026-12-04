let latestCommand = 0;
export function beginSandboxCodeOpen() { return ++latestCommand; }
export function isCurrentSandboxCodeOpen(command: number) { return command === latestCommand; }
