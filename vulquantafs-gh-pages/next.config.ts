import type { NextConfig } from "next";

// The coordinates of the repository this build belongs to, resolved like the
// publishing workflows and the Docusaurus site do: GITHUB_REPOSITORY is
// <owner>/<repo>, and the Docker Hub namespace is DOCKERHUB_NAMESPACE with a
// fallback to the owner. An unset or empty variable falls back to the
// upstream, so a plain local build keeps working.
const [owner, repo] = (process.env.GITHUB_REPOSITORY || "VulcanoSoftware/VulquantaFS").split(
  "/",
);
// Docker Hub namespaces and GHCR paths are lowercase, whatever case the
// GitHub account and repository names have.
const dockerHubNamespace = (
  process.env.DOCKERHUB_NAMESPACE || owner
).toLowerCase();

// A preview build lives under <repo>/pr-preview/<n>/; the preview workflow
// sets NEXT_BASE_PATH to that path. Without it the production base applies.
const basePath = (process.env.NEXT_BASE_PATH || `/${repo}`).replace(/\/+$/, "");

const nextConfig: NextConfig = {
  output: "export",
  trailingSlash: true,
  // GitHub Pages serves the site under the repository's exact name,
  // capitals included: the site for vecstack-prog/VulquantaFS answers at
  // /VulquantaFS/, and the all-lowercase spelling is a plain 404. The
  // base path therefore follows the repository name as written in
  // GITHUB_REPOSITORY, like the Pages URL below.
  basePath,
  assetPrefix: basePath,
  images: {
    loader: "custom",
    loaderFile: "image-loader.js",
  },
  // Read through app/lib/coordinates.ts. The images match what
  // docker-publish.yml pushes: <namespace>/vulquantafs on Docker Hub and
  // ghcr.io/<owner>/<repo>/vulquantafs on GHCR.
  env: {
    NEXT_PUBLIC_DOCKERHUB_IMAGE: `${dockerHubNamespace}/vulquantafs`,
    NEXT_PUBLIC_GHCR_IMAGE: `ghcr.io/${owner}/${repo}/vulquantafs`.toLowerCase(),
    NEXT_PUBLIC_PAGES_URL: `https://${owner.toLowerCase()}.github.io/${repo}`,
    NEXT_PUBLIC_BASE_PATH: basePath,
    // Set by pages-preview.yml: the pull request this build previews.
    NEXT_PUBLIC_PREVIEW_PR: process.env.PREVIEW_PR || "",
    // The image tag the generated docker commands use. Production: latest.
    // A pull request preview: the docker-preview.yml image of the same
    // commit (preview-<12 hex>), so the commands run the code being shown.
    NEXT_PUBLIC_IMAGE_TAG: process.env.IMAGE_TAG || "latest",
    // Whether docker-preview.yml also pushes preview images to Docker Hub
    // (it needs credentials there; GHCR always gets them).
    NEXT_PUBLIC_PREVIEW_DOCKERHUB: process.env.PREVIEW_DOCKERHUB || "",
  },
};

export default nextConfig;
