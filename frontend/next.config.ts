import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  reactCompiler: true,
  async rewrites() {
    // Use env override when running under Docker Compose; fall back to local dev port 7083
    const isDev = process.env.NODE_ENV === 'development';
    const target = process.env.GATEWAY_URL || (isDev ? 'http://127.0.0.1:7083' : 'http://gateway:7083');
    console.log(`[Next.js] Rewriting /gateway to ${target}`);
    return [
      {
        source: '/gateway/:path*',
        destination: `${target}/:path*`,
      },
      // Ensure Swagger UI can fetch OpenAPI when loaded via /gateway/docs
      {
        source: '/openapi.json',
        destination: `${target}/openapi.json`,
      },
    ];
  },
};

export default nextConfig;
