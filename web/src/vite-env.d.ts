/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_AI_BOX_PUBLIC_ORIGIN?: string;
  readonly VITE_OIDC_AUTHORITY?: string;
  readonly VITE_OIDC_CLIENT_ID?: string;
  readonly VITE_PUBLIC_DEMO_MODE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
