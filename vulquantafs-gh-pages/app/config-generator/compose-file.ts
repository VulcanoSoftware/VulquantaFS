// Writes the docker-compose.yml: from the settings in the form alone, or from
// those settings and what an imported file had besides them.

import {
  composeText,
  engineLogYaml,
  logContainerYaml,
  LogSettings,
} from "./log-container";
import { yamlLines } from "./compose-yaml";

export type Mapping = Record<string, unknown>;

// What the form has no field for in an imported compose file. It goes into
// the new file unchanged.
export interface KeptCompose {
  fileName: string;
  service: string;
  // null when the file leaves the name of the container to Docker.
  container: string | null;
  // An image, or a way to build one, other than those the form offers.
  source: { image: string | null; build?: unknown } | null;
  // Settings of the server's service, by name.
  keys: Mapping;
  environment: Mapping;
  ports: unknown[];
  extraHosts: unknown[] | Mapping;
  dependsOn: Mapping;
  // How the data directory is mounted: what comes after the path in the short
  // notation, or the long notation.
  mount: { mode: string } | { long: Mapping };
  // The path of the data directory has variables (${DATA}) in it.
  hostPathHasVariables: boolean;
  // Where the file mounts that directory in the container. Images from before
  // the project got its name have another place for it than ``dataDir``.
  dataDir: string;
  volumes: unknown[];
  // The other services, and the other blocks of the file.
  services: Mapping;
  top: Mapping;
}

export interface ComposeOptions {
  engine: "docker" | "podman";
  containerName: string;
  dataDir: string;
  hostPath: string;
  // Image with its tag; null uses ``kept.source``.
  image: string | null;
  asRoot: boolean;
  memory: string | null;
  ports: number[];
  hostGateway: boolean;
  memoryMonitor: boolean;
  memoryTracing: boolean;
  envVars: string[];
  // null leaves the log container out.
  log: LogSettings | null;
  kept: KeptCompose | null;
}

const GATEWAY = "host.docker.internal";

// The ports of the container an entry under ``ports`` opens; null when only
// Docker can tell (a variable).
const containerPorts = (entry: unknown): [number, number] | null => {
  const long = entry !== null && typeof entry === "object" && "target" in entry;
  const text = String(long ? (entry as Mapping).target : entry);
  const found = /(?:^|:)(\d+)(?:-(\d+))?(?:\/\w+)?$/.exec(text);
  return found ? [Number(found[1]), Number(found[2] ?? found[1])] : null;
};

// The ports of the form that an imported file does not open. That can be on
// purpose: behind a reverse proxy they have to stay closed.
export const closedPorts = (kept: KeptCompose, ports: number[]): number[] => {
  if ("network_mode" in kept.keys) return [];
  const open = kept.ports.map(containerPorts);
  if (open.includes(null)) return [];
  return ports.filter((p) => !open.some((range) => range && range[0] <= p && p <= range[1]));
};

// What an imported file does about an environment variable. A line for it in
// the new file would go before the one in an ``env_file``, which the page
// cannot see into: "unknown".
export const passesVariable = (
  kept: KeptCompose,
  name: string
): "yes" | "no" | "unknown" =>
  name in kept.environment ? "yes" : "env_file" in kept.keys ? "unknown" : "no";

const hasDeployLimits = (keys: Mapping): boolean => {
  const deploy = keys.deploy as { resources?: { limits?: unknown } } | null | undefined;
  return typeof deploy?.resources?.limits === "object" && deploy.resources.limits !== null;
};

const isEmpty = (value: unknown): boolean =>
  Array.isArray(value)
    ? value.length === 0
    : typeof value === "object" && value !== null && Object.keys(value).length === 0;

// ``value`` under ``key`` of a service, nothing when there is none.
const block = (key: string, value: unknown): string[] =>
  isEmpty(value) ? [] : yamlLines({ [key]: value }, 4);

const mountLines = (kept: KeptCompose, hostPath: string, dataDir: string): string[] => {
  const text = (value: string) =>
    kept.hostPathHasVariables ? value : value.replace(/\$/g, "$$$$");
  if ("mode" in kept.mount)
    return yamlLines([`${text(hostPath)}:${dataDir}${kept.mount.mode}`], 6);
  return yamlLines(
    [
      {
        ...kept.mount.long,
        ...(text(hostPath) === kept.mount.long.source ||
        (kept.hostPathHasVariables && hostPath.includes("$"))
          ? {}
          : { type: /[\\/]|^[.~]/.test(hostPath) ? "bind" : "volume" }),
        source: text(hostPath),
        target: dataDir,
      },
    ],
    6
  );
};

// A mount inside directory ``from`` of the container, in ``to`` instead.
const moved = (entry: unknown, from: string, to: string): unknown => {
  if (from === to) return entry;
  if (typeof entry === "string") return entry.replace(`:${from}/`, `:${to}/`);
  const { target } = entry as Mapping;
  return typeof target === "string" && target.startsWith(`${from}/`)
    ? { ...(entry as Mapping), target: to + target.slice(from.length) }
    : entry;
};

export const composeFile = (options: ComposeOptions): string => {
  const { engine, kept, memory, log, hostPath, dataDir } = options;
  const service = kept?.service ?? options.containerName;
  // Without a name in the file, one that is different in every project.
  const container = kept
    ? (kept.container ?? `\${COMPOSE_PROJECT_NAME}-${service}`)
    : options.containerName;
  const logs = `${service}-logs`;

  // What the file says itself goes before what the form always writes.
  const rest: Mapping = { ...kept?.keys };
  const fixed = (key: string, standard: string[]): string[] => {
    if (!(key in rest)) return standard;
    const value = rest[key];
    delete rest[key];
    return block(key, value);
  };
  if (options.asRoot) delete rest.user;
  // Docker refuses mem_limit next to any limit in this block.
  const inDeploy = hasDeployLimits(rest);
  if (inDeploy && memory) {
    const deploy = rest.deploy as { resources: { limits: Mapping } };
    const limits = { ...deploy.resources.limits, memory };
    rest.deploy = { ...deploy, resources: { ...deploy.resources, limits } };
  }
  const ownSource = options.image === null ? kept?.source : null;
  const volumes =
    kept && !ownSource
      ? kept.volumes.map((entry) => moved(entry, kept.dataDir, dataDir))
      : (kept?.volumes ?? []);
  // Only for an image that is built here.
  if (!ownSource && String(rest.pull_policy) === "build") delete rest.pull_policy;

  const dependsOn = {
    ...(log ? { [logs]: { condition: "service_healthy" } } : {}),
    ...kept?.dependsOn,
  };
  const extraHosts = kept?.extraHosts ?? [];
  const hasGateway = Array.isArray(extraHosts)
    ? extraHosts.some((host) => String(host).startsWith(GATEWAY))
    : GATEWAY in extraHosts;
  const addGateway = options.hostGateway && !hasGateway;

  const environment: Mapping = {
    ...(kept ? kept.environment : { MALLOC_ARENA_MAX: "2" }),
    ...(options.memoryMonitor ? { VULQUANTAFS_MEMORY_MONITOR: "1" } : {}),
    ...(options.memoryMonitor && options.memoryTracing
      ? { VULQUANTAFS_TRACEMALLOC: "1" }
      : {}),
  };
  for (const name of options.envVars)
    if (!kept || passesVariable(kept, name) === "no") environment[name] = `\${${name}}`;

  const head = kept?.top.name !== undefined ? yamlLines({ name: kept.top.name }, 0) : [];
  const top = Object.entries(kept?.top ?? {}).filter(([key]) => key !== "name");

  return [
    ...head,
    "services:",
    ...yamlLines({ [service]: "" }, 2).map((line) => line.replace(/ (''|"")$/, "")),
    ...(ownSource
      ? [
          ...(ownSource.image ? block("image", ownSource.image) : []),
          ...("build" in ownSource ? block("build", ownSource.build) : []),
        ]
      : [`    image: ${options.image}`]),
    // The log container finds the server by its name.
    ...(kept && kept.container === null && !log ? [] : block("container_name", container)),
    ...(options.asRoot ? ["    user: root"] : []),
    ...fixed("pull_policy", kept ? [] : ["    pull_policy: always"]),
    ...fixed("restart", kept ? [] : ["    restart: unless-stopped"]),
    ...block("depends_on", dependsOn),
    ...fixed("logging", engineLogYaml(engine)),
    ...(memory && !inDeploy ? [`    mem_limit: ${memory}`] : []),
    ...(memory ? [`    memswap_limit: ${memory}`] : []),
    ...block("ports", [...(kept?.ports ?? []), ...options.ports.map((p) => `${p}:${p}`)]),
    ...block(
      "extra_hosts",
      !addGateway
        ? extraHosts
        : Array.isArray(extraHosts)
          ? [...extraHosts, `${GATEWAY}:host-gateway`]
          : { ...extraHosts, [GATEWAY]: "host-gateway" }
    ),
    ...block("environment", environment),
    "    volumes:",
    ...(kept
      ? mountLines(kept, hostPath, ownSource ? kept.dataDir : dataDir)
      : [`      - ${composeText(`${hostPath}:${dataDir}`)}`]),
    ...(volumes.length > 0 ? yamlLines(volumes, 6) : []),
    ...Object.entries(rest).flatMap(([key, value]) => yamlLines({ [key]: value }, 4)),
    ...(log ? logContainerYaml(logs, container, log) : []),
    ...Object.entries(kept?.services ?? {}).flatMap(([name, value]) => [
      "",
      ...yamlLines({ [name]: value }, 2),
    ]),
    ...top.flatMap(([key, value]) => ["", ...yamlLines({ [key]: value }, 0)]),
    "",
  ].join("\n");
};
