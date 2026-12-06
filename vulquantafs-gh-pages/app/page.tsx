import Link from "next/link";
import logo from "./logo.png";

// Three ways into the project, presented as equal cards: the generator, the
// guided setup and the documentation. The grid is one column on a phone and
// three columns from the medium breakpoint, and every card keeps its action
// pinned to the bottom so the row stays aligned whatever the labels wrap to.
export default function Home() {
  return (
    <div className="min-h-screen bg-gradient-to-br from-slate-900 to-slate-800">
      <div className="container mx-auto px-4 py-12 sm:px-6">
        <header className="text-center mb-12 sm:mb-16">
          <img
            src={logo.src}
            alt="VulquantaFS logo"
            className="w-24 h-24 mx-auto mb-6 sm:w-28 sm:h-28"
          />
          <h1 className="text-4xl font-bold text-white mb-4 sm:text-5xl">
            VulquantaFS
          </h1>
          <p className="text-lg text-slate-300 max-w-2xl mx-auto sm:text-xl">
            Telegram becomes a WebDAV server.
          </p>
        </header>

        <div className="grid grid-cols-1 gap-6 max-w-5xl mx-auto mb-16 md:grid-cols-3 md:gap-8">
          <Link href="/config-generator" className="group h-full">
            <div className="flex h-full flex-col items-center rounded-xl border border-slate-700 bg-slate-800 p-6 text-center shadow-lg transition-all duration-300 group-hover:border-blue-600 group-hover:shadow-xl sm:p-8">
              <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-lg bg-blue-500 sm:h-14 sm:w-14">
                <svg
                  className="h-6 w-6 text-white sm:h-7 sm:w-7"
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z"
                  />
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M15 12a3 3 0 11-6 0 3 3 0 016 0z"
                  />
                </svg>
              </div>
              <h2 className="mb-2 text-xl font-semibold text-white sm:text-2xl">
                Config Generator
              </h2>
              <div className="mt-auto text-blue-400 font-medium group-hover:text-blue-300">
                Generate Config &rarr;
              </div>
            </div>
          </Link>

          <Link href="/getting-started" className="group h-full">
            <div className="flex h-full flex-col items-center rounded-xl border border-slate-700 bg-slate-800 p-6 text-center shadow-lg transition-all duration-300 group-hover:border-amber-500 group-hover:shadow-xl sm:p-8">
              <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-lg bg-amber-500 sm:h-14 sm:w-14">
                <svg
                  className="h-6 w-6 text-white sm:h-7 sm:w-7"
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M13 10V3L4 14h7v7l9-11h-7z"
                  />
                </svg>
              </div>
              <h2 className="mb-2 text-xl font-semibold text-white sm:text-2xl">
                Getting Started
              </h2>
              <div className="mt-auto text-amber-400 font-medium group-hover:text-amber-300">
                Get Started &rarr;
              </div>
            </div>
          </Link>

          <Link href="/docs" className="group h-full">
            <div className="flex h-full flex-col items-center rounded-xl border border-slate-700 bg-slate-800 p-6 text-center shadow-lg transition-all duration-300 group-hover:border-green-600 group-hover:shadow-xl sm:p-8">
              <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-lg bg-green-500 sm:h-14 sm:w-14">
                <svg
                  className="h-6 w-6 text-white sm:h-7 sm:w-7"
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M12 6.253v13m0-13C10.832 5.477 9.246 5 7.5 5S4.168 5.477 3 6.253v13C4.168 18.477 5.754 18 7.5 18s3.332.477 4.5 1.253m0-13C13.168 5.477 14.754 5 16.5 5c1.747 0 3.332.477 4.5 1.253v13C19.832 18.477 18.247 18 16.5 18c-1.746 0-3.332.477-4.5 1.253"
                  />
                </svg>
              </div>
              <h2 className="mb-2 text-xl font-semibold text-white sm:text-2xl">
                Documentation
              </h2>
              <div className="mt-auto text-green-400 font-medium group-hover:text-green-300">
                Read the Docs &rarr;
              </div>
            </div>
          </Link>
        </div>
      </div>
    </div>
  );
}
