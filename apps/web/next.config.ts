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

const nextConfig: NextConfig = {
  output: "standalone",
  ...(apiBaseUrl ? { env: { NEXT_PUBLIC_API_BASE_URL: apiBaseUrl } } : {}),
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
