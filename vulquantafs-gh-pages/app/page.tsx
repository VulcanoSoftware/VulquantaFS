import Link from "next/link";
import type { ReactNode } from "react";
import logo from "./logo.png";

type CardProps = {
  href: string;
  title: string;
  action: string;
  accent: string;
  border: string;
  text: string;
  icon: ReactNode;
};

// One large navigation card; all three on the page share it, so they line
// up with the same size and spacing, and a row that is not full stays
// centered.
function Card({ href, title, action, accent, border, text, icon }: CardProps) {
  return (
    <Link href={href} className="group block w-full sm:w-[21rem]">
      <div
        className={`h-full bg-slate-800 rounded-xl p-8 shadow-lg hover:shadow-xl transition-all duration-300 border border-slate-700 ${border}`}
      >
        <div className="flex items-center mb-4">
          <div
            className={`w-12 h-12 shrink-0 ${accent} rounded-lg flex items-center justify-center mr-4`}
          >
            {icon}
          </div>
          <h2 className="text-2xl font-semibold text-white">{title}</h2>
        </div>
        <div className={`font-medium ${text}`}>{action} →</div>
      </div>
    </Link>
  );
}

function Icon({ paths }: { paths: string[] }) {
  return (
    <svg
      className="w-6 h-6 text-white"
      fill="none"
      stroke="currentColor"
      viewBox="0 0 24 24"
      aria-hidden="true"
    >
      {paths.map((d) => (
        <path
          key={d}
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeWidth={2}
          d={d}
        />
      ))}
    </svg>
  );
}

export default function Home() {
  return (
    <div className="min-h-screen bg-gradient-to-br from-slate-900 to-slate-800">
      <div className="container mx-auto px-6 py-12">
        <header className="text-center mb-16">
          <img
            src={logo.src}
            alt="VulquantaFS logo"
            className="w-28 h-28 mx-auto mb-6"
          />
          <h1 className="text-5xl font-bold text-white mb-4">VulquantaFS</h1>
          <p className="text-xl text-slate-300 max-w-2xl mx-auto">
            Telegram becomes a WebDAV server.
          </p>
        </header>

        <div className="flex flex-wrap justify-center gap-8 max-w-6xl mx-auto mb-16">
          <Card
            href="/config-generator"
            title="Config Generator"
            action="Generate Config"
            accent="bg-blue-500"
            border="group-hover:border-blue-600"
            text="text-blue-400 group-hover:text-blue-300"
            icon={
              <Icon
                paths={[
                  "M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z",
                  "M15 12a3 3 0 11-6 0 3 3 0 016 0z",
                ]}
              />
            }
          />
          <Card
            href="/getting-started"
            title="Getting Started"
            action="Set up VulquantaFS"
            accent="bg-emerald-500"
            border="group-hover:border-emerald-600"
            text="text-emerald-400 group-hover:text-emerald-300"
            icon={<Icon paths={["M13 10V3L4 14h7v7l9-11h-7z"]} />}
          />
          <Card
            href="/docs"
            title="Documentation"
            action="Read the docs"
            accent="bg-violet-500"
            border="group-hover:border-violet-600"
            text="text-violet-400 group-hover:text-violet-300"
            icon={
              <Icon
                paths={[
                  "M12 6.253v13m0-13C10.832 5.477 9.246 5 7.5 5S4.168 5.477 3 6.253v13C4.168 18.477 5.754 18 7.5 18s3.332.477 4.5 1.253m0-13C13.168 5.477 14.754 5 16.5 5c1.747 0 3.332.477 4.5 1.253v13C19.832 18.477 18.247 18 16.5 18c-1.746 0-3.332.477-4.5 1.253",
                ]}
              />
            }
          />
        </div>
      </div>
    </div>
  );
}
