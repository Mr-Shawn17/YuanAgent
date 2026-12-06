import type { Metadata } from "next";

import "./globals.css";

export const metadata: Metadata = {
  title: "阿元 · Agent 控制台",
  description: "集成工具、RAG 与多智能体编排的日常聊天智能体",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="zh-CN">
      <body className="bg-canvas text-ink antialiased">{children}</body>
    </html>
  );
}
