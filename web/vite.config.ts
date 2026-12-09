import { defineConfig, loadEnv, type Plugin, type PreviewServer, type ViteDevServer } from "vite";
import react from "@vitejs/plugin-react";

const DEDICATED_PATHS = new Set([
  "/line/account-link",
  "/line/account-link/result",
  "/auth/callback",
]);

function dedicatedSecurityHeaders(
  keycloakOrigin: string,
  testCookieProbe: boolean,
): Plugin {
  const contentSecurityPolicy = [
    "default-src 'none'",
    "script-src 'self'",
    `connect-src 'self' ${keycloakOrigin}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    "worker-src 'none'",
    "frame-src 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
    "form-action 'self' https://access.line.me",
  ].join("; ");

  const configure = (server: ViteDevServer | PreviewServer) => {
    server.middlewares.use((request, response, next) => {
      let pathname = "";
      try {
        pathname = new URL(request.url ?? "/", "http://vite.invalid").pathname;
      } catch {
        next();
        return;
      }
      if (DEDICATED_PATHS.has(pathname)) {
        const setHeader = response.setHeader.bind(response);
        response.setHeader = ((name: string, value: string | number | readonly string[]) => (
          setHeader(
            name,
            name.toLowerCase() === "cache-control" ? "no-store" : value,
          )
        )) as typeof response.setHeader;
        response.setHeader("Cache-Control", "no-store");
        response.setHeader("Pragma", "no-cache");
        response.setHeader("Referrer-Policy", "same-origin");
        response.setHeader("X-Frame-Options", "DENY");
        response.setHeader("X-Content-Type-Options", "nosniff");
        response.setHeader("Cross-Origin-Opener-Policy", "same-origin");
        response.setHeader("Content-Security-Policy", contentSecurityPolicy);
      }
      if (testCookieProbe) {
        response.setHeader(
          "X-AIBox-Test-Web-Cookie-Present",
          request.headers.cookie ? "true" : "false",
        );
      }
      next();
    });
  };

  return {
    name: "aibox-dedicated-page-security-headers",
    configureServer: configure,
    configurePreviewServer: configure,
  };
}

export default defineConfig(({ mode }) => {
  const environment = loadEnv(mode, process.cwd(), "");
  const authority = environment.VITE_OIDC_AUTHORITY
    ?? "http://localhost:8081/realms/aibox";
  const keycloakOrigin = new URL(authority).origin;
  const testCookieProbeRequested = environment.AI_BOX_TEST_WEB_COOKIE_PROBE === "true";
  if (
    testCookieProbeRequested
    && environment.AI_BOX_DEPLOYMENT_ENVIRONMENT !== "TEST"
  ) {
    throw new Error("The Web cookie probe is available only in TEST");
  }
  const testCookieProbe = testCookieProbeRequested;

  return {
    plugins: [react(), dedicatedSecurityHeaders(keycloakOrigin, testCookieProbe)],
    server: {
      host: "0.0.0.0",
      port: 5173,
      hmr: false,
    },
  };
});
