import type { Metadata } from "next";
import { GeistMono } from "geist/font/mono";
import { GeistSans } from "geist/font/sans";
import "./globals.css";
import logo from "./logo.png";
import { AppearanceProvider } from "./appearance/AppearanceProvider";
import { PAGES_URL } from "./lib/coordinates";
import { ThemeProvider } from "./theme-provider";

export const metadata: Metadata = {
  metadataBase: new URL(new URL(PAGES_URL).origin),
  title: "VulquantaFS - Telegram File System",
  description:
    "Transform your Telegram into a powerful cloud storage solution",
  openGraph: {
    images: [{ url: logo.src }],
  },
  twitter: {
    card: "summary_large_image",
    images: [logo.src],
  },
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body
        className={`${GeistSans.variable} ${GeistMono.variable} antialiased`}
      >
        <ThemeProvider>
          <AppearanceProvider>
            {children}
          </AppearanceProvider>
        </ThemeProvider>
      </body>
    </html>
  );
}
