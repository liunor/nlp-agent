// browser-fs-access 0.29 omits its declaration entry from package exports.
declare module "browser-fs-access" {
  export function fileSave(blob: Blob, options: { fileName: string; extensions: string[]; description: string }): Promise<unknown>;
}
