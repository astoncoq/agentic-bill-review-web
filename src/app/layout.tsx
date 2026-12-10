import "./globals.css";
import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "Open Telco IT · Agentic Bill Review",
  description: "Agentic Bill Review demo workspace"
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return <html lang="es"><body>{children}</body></html>;
}
