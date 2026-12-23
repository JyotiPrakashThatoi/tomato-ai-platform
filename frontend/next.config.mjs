/** @type {import('next').NextConfig} */
const nextConfig = {
  output: "standalone",
  async rewrites() {
    const internalApi = process.env.INTERNAL_API_URL || "http://127.0.0.1:8000";
    return [
      { source: "/api/:path*", destination: `${internalApi}/api/:path*` },
      { source: "/v1/:path*", destination: `${internalApi}/v1/:path*` },
      { source: "/mcp", destination: `${internalApi}/mcp` },
      { source: "/health", destination: `${internalApi}/health` },
    ];
  },
};

export default nextConfig;
