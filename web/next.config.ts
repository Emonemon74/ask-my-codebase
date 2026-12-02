import type { NextConfig } from "next";

// The Python API. Locally it runs on 8020 (other projects on this machine use 8000/8010);
// a deployment sets API_URL, e.g. https://ask-my-codebase-api.up.railway.app
const API = process.env.API_URL?.replace(/\/$/, "") ?? `http://127.0.0.1:${process.env.API_PORT ?? "8020"}`;

const nextConfig: NextConfig = {
  output: "standalone", // a self-contained server for the Docker image (web/Dockerfile)
  cacheComponents: true,
  partialPrefetching: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
  // The browser only ever talks to this app; /api/* is proxied to the Python service (no CORS needed).
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API}/api/:path*` }];
  },
  async headers() {
    return [{ source: "/:path*", headers: [{ key: "Referrer-Policy", value: "strict-origin-when-cross-origin" }] }];
  },
};

export default nextConfig;
