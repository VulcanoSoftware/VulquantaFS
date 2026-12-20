// Where this copy of the project lives: the Docker images it publishes and
// the GitHub Pages site it is served from.
//
// next.config.ts derives these from GITHUB_REPOSITORY and
// DOCKERHUB_NAMESPACE at build time (the same inputs the publishing
// workflows use) and exposes them as NEXT_PUBLIC_* variables, so the
// config generator and the guides show the images of the fork they were
// built from. Nothing here is rewritten after the fact. The fallbacks only
// apply when the app is built without next.config.ts, e.g. by a tool that
// bypasses it.
//
// The variables must be read as literal `process.env.NEXT_PUBLIC_*`
// expressions: that is what Next.js replaces with the value at build time.

// Docker Hub image without a tag, e.g. "vulcanosoftware/vulquantafs".
export const DOCKERHUB_IMAGE =
  process.env.NEXT_PUBLIC_DOCKERHUB_IMAGE || "vulcanosoftware/vulquantafs";

// GHCR image without a tag, e.g. "ghcr.io/vulcanosoftware/vulquantafs/vulquantafs".
// The workflows publish it as ghcr.io/<owner>/<repo>/<image>.
export const GHCR_IMAGE =
  process.env.NEXT_PUBLIC_GHCR_IMAGE || "ghcr.io/vulcanosoftware/vulquantafs/vulquantafs";

// Tag of the images in generated commands: "latest", or on a pull request
// preview the preview image of that exact commit.
export const IMAGE_TAG = process.env.NEXT_PUBLIC_IMAGE_TAG || "latest";

// A pull request preview build (its commands run unreviewed code).
export const IS_PREVIEW_IMAGE = IMAGE_TAG !== "latest";

// Whether the image tag exists on Docker Hub: always for releases; for a
// preview only when docker-preview.yml has Docker Hub credentials (GHCR
// always gets the preview image).
export const DOCKERHUB_HAS_TAG =
  !IS_PREVIEW_IMAGE || process.env.NEXT_PUBLIC_PREVIEW_DOCKERHUB === "true";

// Root of this repository's GitHub Pages site, without a trailing slash.
export const PAGES_URL =
  process.env.NEXT_PUBLIC_PAGES_URL || "https://vulcanosoftware.github.io/VulquantaFS";
