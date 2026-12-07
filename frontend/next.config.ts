import type { NextConfig } from "next";

// 后端 API 统一走 Next rewrites 代理：浏览器同源访问 /v1/*，免 CORS 且 SSE 可流式透传
const BACKEND = process.env.BACKEND_ORIGIN ?? "http://127.0.0.1:8000";

const nextConfig: NextConfig = {
  output: "standalone",
  // 关闭运行时压缩：compress 中间件会给代理的 SSE 响应套 Content-Encoding: gzip，
  // gzip 缓冲导致 token 流式输出在浏览器端整段延迟（curl 无此头所以难复现）
  compress: false,
  async rewrites() {
    return [
      { source: "/v1/:path*", destination: `${BACKEND}/v1/:path*` },
      { source: "/health", destination: `${BACKEND}/health` },
    ];
  },
};

export default nextConfig;
