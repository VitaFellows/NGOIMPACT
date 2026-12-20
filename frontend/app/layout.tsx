import type { Metadata } from "next";
import localFont from "next/font/local";
import Link from "next/link";
import "./globals.css";
import { OnboardingRail } from "@/components/OnboardingRail";
import { SiteNav } from "@/components/SiteNav";

// Stored in app/fonts (see its README) so the build never downloads from Google Fonts.
const spaceGrotesk = localFont({ src: "./fonts/SpaceGrotesk-latin-var.woff2", weight: "500 700", variable: "--font-display" });
const sourceSans3 = localFont({ src: "./fonts/SourceSans3-latin-var.woff2", weight: "400 700", variable: "--font-body" });
const ibmPlexMono = localFont({
  src: [
    { path: "./fonts/IBMPlexMono-latin-400.woff2", weight: "400" },
    { path: "./fonts/IBMPlexMono-latin-500.woff2", weight: "500" },
  ],
  variable: "--font-mono",
});

export const metadata: Metadata = {
  title: "Imparency",
  description: "A donation ledger you can actually read: every rupee traced from your hand to a verified NGO.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className={`${spaceGrotesk.variable} ${sourceSans3.variable} ${ibmPlexMono.variable}`}>
      <body className="min-h-screen font-sans antialiased">
        <header className="sticky top-0 z-40 border-b-2 border-navy bg-paper/90 backdrop-blur-sm">
          <nav className="mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-x-6 gap-y-3 px-4 py-5" aria-label="Primary">
            <Link href="/" className="font-display text-xl font-semibold tracking-tight text-navy">
              Imparency<span className="text-teal">.</span>
            </Link>
            <SiteNav />
          </nav>
        </header>

        <main className="mx-auto max-w-5xl px-4 py-10">{children}</main>

        <OnboardingRail />

        <footer className="mt-16 border-t-2 border-navy bg-navy text-paper/80">
          <div className="mx-auto max-w-5xl space-y-3 px-4 py-8 text-sm">
            <p className="font-display text-base text-paper">Imparency</p>
            <p className="max-w-xl">
              Every donation on this page is a ledger entry: who gave, who received it, and who verified the receiver.
              Nothing is marked verified without a person checking it first.
            </p>
            <p className="pt-2 text-xs text-paper/60">
              <Link href="/admin/login" className="underline decoration-paper/30 hover:text-paper hover:decoration-paper">
                Platform staff sign-in
              </Link>
            </p>
          </div>
        </footer>
      </body>
    </html>
  );
}
