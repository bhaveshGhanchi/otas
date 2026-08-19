/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_UASAM_ENDPOINT?: string;
  readonly VITE_BRAIN_ENDPOINT?: string;
  readonly VITE_OTAS_ENDPOINT?: string;
  readonly VITE_GOVERNOR_ENDPOINT?: string;
  readonly VITE_JAEGER_TRACE_URL_TEMPLATE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}

declare module "*?raw" {
  const content: string;
  export default content;
}
