// Reads an existing docker-compose.yml back into the form.
//
// What the form has a field for becomes a setting. Everything else in the
// file, such as other services, networks and volumes, is kept as it is and
// written out again by ``composeFile``. What neither is possible for is
// reported in ``notes``.

import { DOCKERHUB_IMAGE, GHCR_IMAGE, IMAGE_TAG } from "../lib/coordinates";
import { KeptCompose, Mapping } from "./compose-file";
import { RawScalar, readYaml } from "./compose-yaml";
import { engineLogYaml, LOG_DEFAULTS, LogSettings, logPeriodOf, logSettingsError } from "./log-container";

export interface ImportedCompose {
  kept: KeptCompose;
  engine: "docker" | "podman";
  registry: "dockerhub" | "ghcr" | "file";
  // null when the file has none.
  hostPath: string | null;
  asRoot: boolean;
  memoryLimit: string;
  memoryMonitor: boolean;
  memoryTracing: boolean;
  log: LogSettings | null;
  // What was kept as it is, in words.
  unchanged: string[];
  notes: string[];
}

// The names the project had before, for files of that time.
const OLD_NAMES = "tgdcfs|tgfs";
const NAMES = `vulquantafs|${OLD_NAMES}`;
const IMAGE = new RegExp(`(?:^|/)(?:${NAMES})(?=$|[:@$])`, "i");
const OLD_IMAGE = new RegExp(`(?:^|/)(?:${OLD_NAMES})(?=$|[:@$])`, "i");
const OLD_DATA_DIRS = ["/home/tgdcfs/.tgdcfs", "/home/tgfs/.tgfs"];

const isMapping = (value: unknown): value is Mapping =>
  typeof value === "object" &&
  value !== null &&
  !Array.isArray(value) &&
  !(value instanceof RawScalar);

const isEmpty = (value: unknown): boolean =>
  value === null || (value instanceof RawScalar && /^(?:|~|null)$/i.test(value.text));

const textOf = (value: unknown): string =>
  typeof value === "string" || (value instanceof RawScalar && !isEmpty(value))
    ? String(value)
    : "";

const mapping = (value: unknown, where: string): Mapping => {
  if (value === undefined || isEmpty(value)) return {};
  if (!isMapping(value)) throw new Error(`"${where}" is not a list of names and values`);
  return { ...value };
};

const list = (value: unknown, where: string): unknown[] => {
  if (value === undefined || isEmpty(value)) return [];
  if (!Array.isArray(value)) throw new Error(`"${where}" is not a list`);
  return value;
};

const hasVariables = (text: string): boolean => text.replace(/\$\$/g, "").includes("$");

// ``environment`` is a mapping, or a list of NAME=value.
const environmentOf = (value: unknown, where: string): Mapping =>
  Array.isArray(value)
    ? Object.fromEntries(
        value.map((entry) => {
          const [, name, rest] = /^([^=]*)(?:=([\s\S]*))?$/.exec(String(entry)) ?? [];
          return [name, rest ?? null];
        })
      )
    : mapping(value, where);

// ``depends_on`` is a mapping, or a list of names.
const dependsOnOf = (value: unknown, where: string): Mapping =>
  Array.isArray(value)
    ? Object.fromEntries(
        value.map((name) => [String(name), { condition: "service_started" }])
      )
    : mapping(value, where);

// Host path and the rest (":ro") of a mount on one of ``targets``.
const mountOf = (
  entry: unknown,
  targets: string[]
): { source: string; target: string; mount: KeptCompose["mount"] } | null => {
  if (isMapping(entry)) {
    const target = textOf(entry.target).replace(/(?<=.)\/+$/, "");
    return targets.includes(target) && textOf(entry.source) !== ""
      ? { source: textOf(entry.source), target, mount: { long: entry } }
      : null;
  }
  const text = textOf(entry);
  for (const target of targets) {
    const at = text.indexOf(`:${target}`);
    if (at < 1) continue;
    const found = /^\/*(:[^:/]*)?$/.exec(text.slice(at + 1 + target.length));
    if (found)
      return { source: text.slice(0, at), target, mount: { mode: found[1] ?? "" } };
  }
  return null;
};

// "3gb" and a plain number of bytes are written as the form writes them.
const memoryOf = (value: unknown): string | null => {
  const found = /^([1-9]\d*(?:\.\d+)?)\s*(?:([kmg])i?b?|b)?$/i.exec(textOf(value).trim());
  return found ? found[1] + (found[2] ?? "b").toLowerCase() : null;
};

const isLogContainer = (service: unknown): service is Mapping => {
  if (!isMapping(service) || !/vector/.test(textOf(service.image))) return false;
  const { environment } = service;
  return (
    isMapping(environment) &&
    ["LOG_NAME", "LOG_HOST_DIR", "LOG_MAX_TOTAL_MB"].every((name) => name in environment)
  );
};

const logSettingsOf = (environment: Mapping): LogSettings => {
  const number = (name: string, standard: number) => {
    const text = textOf(environment[name]);
    return text === "" ? standard : Number(text);
  };
  return {
    dir: textOf(environment.LOG_HOST_DIR).replace(/\$\$/g, "$"),
    separateDisk: textOf(environment.LOG_SEPARATE_DISK) !== "false",
    split: logPeriodOf(textOf(environment.LOG_PERIOD)) ?? LOG_DEFAULTS.split,
    splitMb: number("LOG_SPLIT_MB", LOG_DEFAULTS.splitMb),
    gzipLevel: number("LOG_GZIP_LEVEL", LOG_DEFAULTS.gzipLevel),
    keepDays: number("LOG_KEEP_DAYS", LOG_DEFAULTS.keepDays),
    maxTotalMb: number("LOG_MAX_TOTAL_MB", LOG_DEFAULTS.maxTotalMb),
  };
};

// The services that run the server; the web page (vulquantafs-fe) is not one.
const serversOf = (services: Mapping, dataDirs: string[]): string[] => {
  const names = Object.keys(services);
  const where = (test: (service: Mapping, name: string) => boolean) =>
    names.filter((name) => {
      const service = services[name];
      return isMapping(service) && test(service, name);
    });
  const byImage = where((service) => IMAGE.test(textOf(service.image)));
  if (byImage.length > 0) return byImage;
  const byMount = where(
    ({ volumes }) =>
      Array.isArray(volumes) && volumes.some((entry) => mountOf(entry, dataDirs) !== null)
  );
  if (byMount.length > 0) return byMount;
  const isName = new RegExp(`^(?:${NAMES})$`, "i");
  return where(
    (service, name) => isName.test(name) || isName.test(textOf(service.container_name))
  );
};

const quoted = (names: string[]): string => names.join(", ");

export const importCompose = (
  text: string,
  fileName: string,
  dataDir: string
): ImportedCompose => {
  const file = readYaml(text);
  if (!isMapping(file)) throw new Error("it is empty, or not a compose file");
  if (!("services" in file)) {
    if ("vulquantafs" in file || "stores" in file || "filesystems" in file)
      throw new Error(
        'this is a config.yaml. Use the button "Load Existing config.yaml" for it'
      );
    throw new Error('it has no "services"');
  }

  const notes: string[] = [];
  const { services: allServices, ...top } = file;
  // Docker ignores it and warns about it.
  delete top.version;
  const services = mapping(allServices, "services");
  const dataDirs = [dataDir, ...OLD_DATA_DIRS];
  const servers = serversOf(services, dataDirs);
  if (servers.length === 0)
    throw new Error("none of the services in it is a VulquantaFS server");
  const service = servers[0];
  if (servers.length > 1)
    notes.push(
      `The file has more than one VulquantaFS server. The form shows "${service}"; ${quoted(servers.slice(1))} did not change.`
    );
  const at = `services.${service}`;
  const keys = mapping(services[service], at);
  delete services[service];
  const take = (key: string): unknown => {
    const value = keys[key];
    delete keys[key];
    return value;
  };

  const container = textOf(take("container_name")) || null;
  const dependsOn = dependsOnOf(take("depends_on"), `${at}.depends_on`);

  // The log container is made anew from its settings.
  let log: LogSettings | null = null;
  const logContainers = Object.keys(services).filter((name) => {
    const found = services[name];
    return (
      isLogContainer(found) &&
      (name === `${service}-logs` ||
        textOf((found.environment as Mapping).LOG_NAME) === (container ?? service))
    );
  });
  if (logContainers.length > 0) {
    const name = logContainers[0];
    log = logSettingsOf((services[name] as Mapping).environment as Mapping);
    delete services[name];
    delete dependsOn[name];
    if (logSettingsError(log))
      notes.push("The settings of the log files need a correction, see below.");
  }

  // ------------------------------------------------------------ environment
  const environment = environmentOf(take("environment"), `${at}.environment`);
  const takeSwitch = (name: string): boolean => {
    const value = textOf(environment[name]);
    if (hasVariables(value)) return false;
    delete environment[name];
    return value === "1";
  };
  const memoryTracing = takeSwitch("VULQUANTAFS_TRACEMALLOC");
  const memoryMonitor = takeSwitch("VULQUANTAFS_MEMORY_MONITOR") || memoryTracing;

  // ------------------------------------------------------------------ image
  const image = textOf(take("image"));
  const build = take("build");
  const [, imageName, tag] = /^(?:docker\.io\/)?(.*?)(?::([^:/]*))?$/.exec(image) ?? [];
  const isOurs = imageName === DOCKERHUB_IMAGE || imageName === GHCR_IMAGE;
  const isPreview = (tag ?? "").startsWith("preview-");
  const isNewest = [undefined, "latest", IMAGE_TAG].includes(tag);
  let registry: ImportedCompose["registry"] = "file";
  let source: KeptCompose["source"] = null;
  if (build === undefined && isOurs && (isNewest || isPreview)) {
    registry = imageName === GHCR_IMAGE ? "ghcr" : "dockerhub";
    if (isPreview && tag !== IMAGE_TAG)
      notes.push(
        `Your file used a test version (${image}). The new one uses ${imageName}:${IMAGE_TAG}.`
      );
  } else if (build === undefined && OLD_IMAGE.test(image)) {
    registry = "dockerhub";
    notes.push(
      `The image ${image} is from before the project was called VulquantaFS. The new file uses the newest version.`
    );
  } else if (image !== "" || build !== undefined) {
    source = { image: image || null, ...(build === undefined ? {} : { build }) };
    notes.push(
      build === undefined
        ? `Your file uses the image ${image}, and that stays so. Choose Docker Hub or GHCR below for the newest version of VulquantaFS.`
        : "Your file builds the server itself, and that stays so. Choose Docker Hub or GHCR below to download it instead."
    );
  } else {
    registry = "dockerhub";
    notes.push("Your file has no image. The one of VulquantaFS is used.");
  }

  // ---------------------------------------------------------------- volumes
  const volumes = list(take("volumes"), `${at}.volumes`);
  let hostPath: string | null = null;
  let hostPathHasVariables = false;
  let keptDataDir = dataDir;
  let mount: KeptCompose["mount"] = { mode: "" };
  const mountAt = volumes.findIndex((entry) => mountOf(entry, dataDirs) !== null);
  const found = mountAt < 0 ? null : mountOf(volumes[mountAt], dataDirs);
  if (found) {
    mount = found.mount;
    hostPathHasVariables = hasVariables(found.source);
    hostPath = hostPathHasVariables ? found.source : found.source.replace(/\$\$/g, "$");
    keptDataDir = found.target;
    if (found.target !== dataDir && source === null)
      notes.push(
        `The folder in the container was ${found.target}, from an older version. It is ${dataDir} now.`
      );
  } else {
    notes.push(
      `No folder is connected to ${dataDir} in your file. Fill in the folder of config.yaml below.`
    );
  }
  // A volume without a name or folder in the same place, which Docker does not
  // accept next to the folder in the form.
  const isNameless = (entry: unknown) =>
    !(isMapping(entry) && entry.source) &&
    dataDirs.includes(
      textOf(isMapping(entry) ? entry.target : entry).replace(/(?<=.)\/+$/, "")
    );
  if (!found && volumes.some(isNameless))
    notes.push(
      "Your file keeps the data of the server in a volume without a name. The new file uses the folder below instead, which starts empty: copy the data to it first."
    );
  const otherVolumes = volumes.filter((entry, i) => i !== mountAt && !isNameless(entry));
  for (const entry of otherVolumes) {
    const config = mountOf(entry, [`${keptDataDir}/config.yaml`]);
    if (config)
      notes.push(
        `Your file gets config.yaml from ${config.source}. Put a new config.yaml there, not in the folder below.`
      );
  }

  // ----------------------------------------------------------------- memory
  const limits = [take("mem_limit")];
  if (isMapping(keys.deploy) && isMapping(keys.deploy.resources)) {
    // Docker refuses two different limits, so there can be only one.
    const { resources, ...deploy } = keys.deploy;
    const { limits: deployLimits, ...otherResources } = resources as Mapping;
    if (isMapping(deployLimits) && "memory" in deployLimits) {
      const { memory, ...otherLimits } = deployLimits;
      limits.push(memory);
      const left = {
        ...otherResources,
        ...(Object.keys(otherLimits).length > 0 ? { limits: otherLimits } : {}),
      };
      if (Object.keys(left).length > 0) deploy.resources = left;
      if (Object.keys(deploy).length > 0) keys.deploy = deploy;
      else delete keys.deploy;
    }
  }
  const limit = limits.find((value) => textOf(value) !== "");
  const memoryLimit = memoryOf(limit) ?? "";
  // 0 is no limit as well.
  if (limit !== undefined && memoryLimit === "" && textOf(limit) !== "0")
    notes.push(
      `The memory limit "${textOf(limit)}" cannot be taken over. Fill it in below.`
    );
  const swap = take("memswap_limit");
  if (textOf(swap) !== "" && memoryOf(swap) !== memoryLimit)
    notes.push(
      `memswap_limit was "${textOf(swap)}". The new file gives it the same value as the memory limit, so the server uses no swap.`
    );

  // ------------------------------------------------------- user and logging
  const asRoot = /^(?:root|0)(?::(?:root|0))?$/.test(textOf(keys.user));
  if (asRoot) delete keys.user;
  const logging = isMapping(keys.logging) ? keys.logging : {};
  const driver = textOf(logging.driver);
  const logOptions = isMapping(logging.options) ? logging.options : {};
  const isOwnLog = driver === "" || driver === "json-file" || driver === "k8s-file";
  if (isOwnLog && !("max-size" in logOptions)) {
    delete keys.logging;
    notes.push(
      "In your file Docker kept every message of the server, which fills the disk in the end. The new file limits that."
    );
  }

  const isSame = (value: unknown, lines: string[]) =>
    JSON.stringify(readYaml(lines.join("\n"))) === JSON.stringify({ logging: value });
  if (isSame(keys.logging, engineLogYaml(driver === "k8s-file" ? "podman" : "docker")))
    delete keys.logging;

  const extraHosts = take("extra_hosts");
  const kept: KeptCompose = {
    fileName,
    service,
    container,
    source,
    environment,
    ports: list(take("ports"), `${at}.ports`),
    extraHosts: Array.isArray(extraHosts)
      ? extraHosts
      : mapping(extraHosts, `${at}.extra_hosts`),
    dependsOn,
    mount,
    hostPathHasVariables,
    dataDir: keptDataDir,
    volumes: otherVolumes,
    keys,
    services,
    top,
  };

  const unchanged: string[] = [];
  // What the form writes as well is not worth a mention.
  const usual: Record<string, string> = {
    restart: "unless-stopped",
    pull_policy: "always",
    MALLOC_ARENA_MAX: "2",
  };
  const names = (title: string, from: Mapping) => {
    const found = Object.keys(from).filter((key) => usual[key] !== textOf(from[key]));
    if (found.length > 0) unchanged.push(`${title}: ${quoted(found)}`);
  };
  names("Other containers", services);
  names("Other settings of the server", keys);
  names("Environment variables", environment);
  if (kept.ports.length > 0) unchanged.push("The ports");
  if (otherVolumes.length > 0) unchanged.push("The other folders of the server");
  names("Other parts of the file", top);

  return {
    kept,
    engine: driver === "k8s-file" ? "podman" : "docker",
    registry,
    hostPath,
    asRoot,
    memoryLimit,
    memoryMonitor,
    memoryTracing,
    log,
    unchanged,
    notes,
  };
};
