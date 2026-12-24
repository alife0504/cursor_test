import type { Metadata } from "next";

import { Providers } from "@/lib/providers";

// 字型隨套件自帶：next/font/google 建置時要連 Google，回應異常會讓整個建置失敗
import "@fontsource-variable/noto-sans-tc";
import "./globals.css";

export const metadata: Metadata = {
  title: "TradingAgents-TW",
  description: "台股 / 美股 AI 多智能體交易分析",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="zh-TW" suppressHydrationWarning>
      <body className="min-h-screen bg-background font-sans antialiased">
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
