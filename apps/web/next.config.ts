import fs from "node:fs";
import path from "node:path";
import type { NextConfig } from "next";

function readApiBaseUrlFromRootEnv(): string | undefined {
  if (process.env.NEXT_PUBLIC_API_BASE_URL) {
    return process.env.NEXT_PUBLIC_API_BASE_URL;
  }

  const rootEnvPath = path.resolve(process.cwd(), "../../.env");
  if (!fs.existsSync(rootEnvPath)) {
    return undefined;
  }

  const lines = fs.readFileSync(rootEnvPath, "utf8").split(/\r?\n/);
  for (const line of lines) {
    const match = line.match(/^\s*NEXT_PUBLIC_API_BASE_URL\s*=\s*(.+?)\s*$/);
    if (!match) {
      continue;
    }
    const raw = match[1].replace(/\s+#.*$/, "").trim();
    const unquoted = raw.replace(/^["'](.*)["']$/, "$1").trim();
    if (unquoted.length > 0) {
      return unquoted;
    }
  }
  return undefined;
}

const apiBaseUrl = readApiBaseUrlFromRootEnv();
const resolvedApiOrigin = (() => {
  try {
    return new URL(apiBaseUrl ?? "http://localhost:8000").origin;
  } catch {
    return "http://localhost:8000";
  }
})();

const isDev = process.env.NODE_ENV !== "production";

// Restrictive CSP compatible with Next.js App Router + EventSource:
// - frame-ancestors 'none' blocks clickjacking of approval/review buttons.
// - connect-src allows same-origin and the configured FastAPI origin (plus ws: in dev for HMR).
// - script-src keeps 'unsafe-inline' for Next.js hydration scripts and adds 'unsafe-eval' only in dev.
const contentSecurityPolicy = [
  "default-src 'self'",
  "frame-ancestors 'none'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "img-src 'self' data:",
  "font-src 'self' data:",
  "style-src 'self' 'unsafe-inline'",
  `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ""}`,
  `connect-src 'self' ${resolvedApiOrigin}${isDev ? " ws: wss:" : ""}`,
].join("; ");

const securityHeaders = [
  {
    key: "Content-Security-Policy",
    value: contentSecurityPolicy,
  },
  {
    key: "X-Frame-Options",
    value: "DENY",
  },
  {
    key: "X-Content-Type-Options",
    value: "nosniff",
  },
  {
    key: "Referrer-Policy",
    value: "strict-origin-when-cross-origin",
  },
];

const nextConfig: NextConfig = {
  output: "standalone",
  ...(apiBaseUrl ? { env: { NEXT_PUBLIC_API_BASE_URL: apiBaseUrl } } : {}),
  async headers() {
    return [
      {
        source: "/(.*)",
        headers: securityHeaders,
      },
    ];
  },
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
