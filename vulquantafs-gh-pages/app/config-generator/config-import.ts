// Reads an existing config.yaml back into the form.
//
// Follows the loader (vulquantafs/config.py): the current layout with
// ``backends``, ``stores`` and ``filesystems``, and the tgfs layout with a
// top-level ``telegram`` block, ``private_file_channel``, ``tgfs.metadata``
// keyed by channel and ``telegram.redundancy``, which is translated into
// stores and file systems the same way the loader does it. Configs written
// for earlier releases are recognized by their top-level block name:
// ``tgdcfs`` and ``tgfs`` are read as ``vulquantafs``. Anything the
// form has no field for is reported in ``notes`` instead of being dropped
// silently.

import yaml from "js-yaml";
import { PLAIN_SCALAR_SCHEMA, PlainScalar, serverText } from "./yaml-scalars";
import {
  EncryptionConfig,
  PassphraseSource,
} from "./components/EncryptionField";
import {
  BandwidthConfig,
  BandwidthLimit,
  CACHE_DEFAULTS,
  CacheConfig,
  ConfigData,
  DiscordConfig,
  FilesystemConfig,
  GITLAB_DEFAULTS,
  TOKEN_ROTATION_DEFAULTS,
  SFTP_RATE_LIMIT_FIELDS,
  SftpRateLimitConfig,
  TokenRotationConfig,
  LISTING_DEFAULTS,
  METADATA_PUSH_DEFAULTS,
  DOCKER_HOST_NAME,
  ListingConfig,
  MemoryLimitConfig,
  NetworkConfig,
  PROXY_PROTOCOLS,
  PROXY_SERVICES,
  ProxyEntry,
  newProxyEntry,
  MetadataEntry,
  MetadataLayout,
  MetadataPushConfig,
  MetadataPushMode,
  MetadataType,
  MirrorMode,
  StoreConfig,
  SyncMode,
  TransferConfig,
  UserConfig,
  WriteAck,
  bandwidthLimitError,
  defaultConfig,
  intervalError,
  newBandwidth,
  percentWithoutTest,
  needsReupload,
  newFilesystem,
  newMetadataEntry,
} from "./types";

export interface ImportedConfig {
  config: ConfigData;
  withUserAccountUpload: boolean;
  withUserAccountDownload: boolean;
  // An account block that is used for nothing but the pinned message.
  withUserAccountPinned: boolean;
  // What the form could not take over, one line each.
  notes: string[];
}

type Mapping = Record<string, unknown>;

// The file is parsed with the failsafe schema, so every scalar arrives as
// a string (or null for an empty value). That keeps a Discord channel id
// above 2^53 intact, which the default schema would round as a number;
// the typed accessors below convert what the form stores as numbers and
// booleans. Truthy words follow PyYAML, which the server parses with.
const isMapping = (value: unknown): value is Mapping =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const asMapping = (value: unknown): Mapping =>
  isMapping(value) ? value : {};

const asString = (value: unknown, fallback = ""): string =>
  typeof value === "string" ? value : fallback;

const asNumber = (value: unknown, fallback: number): number => {
  // YAML 1.1 allows "_" in integers (3_128), as the server's loader does.
  const text = asString(value).trim().replace(/^([+-]?\d[\d_]*)$/, (m) => m.replace(/_/g, ""));
  const number = Number(text);
  return text !== "" && Number.isFinite(number) ? number : fallback;
};

// An unquoted YAML 1.1 integer as the server's PyYAML safe_load reads it
// (0b binary, 0 octal, 0x hex, "_" separators, base-60 "1:04"); null when the
// text is not an integer there.
const yamlInt = (value: unknown): number | null => {
  const raw = asString(value).trim();
  if (!/^[-+]?(?:0b[01_]+|0x[0-9a-fA-F_]+|0[0-7_]+|0|[1-9][0-9_]*(?::[0-5]?[0-9])*)$/.test(raw)) {
    return null;
  }
  let text = raw.replace(/_/g, "");
  let sign = 1;
  if (text[0] === "-" || text[0] === "+") {
    if (text[0] === "-") sign = -1;
    text = text.slice(1);
  }
  if (text === "0") return 0;
  if (text.startsWith("0b")) return sign * parseInt(text.slice(2), 2);
  if (text.startsWith("0x")) return sign * parseInt(text.slice(2), 16);
  if (text.startsWith("0")) return sign * parseInt(text, 8);
  if (text.includes(":")) {
    return sign * text.split(":").reduce((acc, part) => acc * 60 + parseInt(part, 10), 0);
  }
  return sign * parseInt(text, 10);
};

// A number that may have a fraction, as PyYAML reads it: "1_000.5", "0:01.5".
const yamlNumber = (value: unknown): number | null => {
  const raw = asString(value).trim();
  const float =
    /^(?:[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*)$/;
  if (!float.test(raw)) return yamlInt(raw);
  const text = raw.replace(/_/g, "");
  const size = text
    .replace(/^[-+]/, "")
    .split(":")
    .reduce((acc, part) => acc * 60 + Number(part), 0);
  return text[0] === "-" ? -size : size;
};

const asBoolean = (value: unknown, fallback: boolean): boolean => {
  const text = asString(value).trim().toLowerCase();
  if (["true", "yes", "on"].includes(text)) return true;
  if (["false", "no", "off"].includes(text)) return false;
  return fallback;
};

const asList = (value: unknown): string[] => {
  if (Array.isArray(value)) {
    return value.map((item) => asString(item).trim()).filter((s) => s !== "");
  }
  const single = asString(value).trim();
  return single !== "" ? [single] : [];
};

class Notes {
  readonly lines: string[] = [];

  add(line: string) {
    if (!this.lines.includes(line)) this.lines.push(line);
  }

  // Report every key the form has no field for.
  unknownKeys(path: string, mapping: Mapping, known: string[]) {
    Object.keys(mapping)
      .filter((key) => !known.includes(key))
      .forEach((key) =>
        this.add(`${path}.${key} is not part of this form and was left out`)
      );
  }

  // A choice outside the allowed values falls back and is reported.
  choice<T extends string>(
    path: string,
    value: unknown,
    allowed: readonly T[],
    fallback: T
  ): T {
    if (value === null || value === undefined) return fallback;
    const text = asString(value);
    if ((allowed as readonly string[]).includes(text)) return text as T;
    this.add(`${path}: unknown value '${text}', using '${fallback}'`);
    return fallback;
  }
}

const METADATA_TYPES: readonly MetadataType[] = [
  "pinned_message",
  "github_repo",
  "gitlab_repo",
];
const LAYOUTS: readonly MetadataLayout[] = ["tree", "document"];
const MIRROR_MODES: readonly MirrorMode[] = ["auto", "forward", "reupload"];
const SYNC_MODES: readonly SyncMode[] = ["inline", "background", "tee"];
const WRITE_ACKS: readonly WriteAck[] = ["primary", "cache"];
const METADATA_PUSH_MODES: readonly MetadataPushMode[] = ["coalesced", "inline"];

// The file system's metadata_push block, back on the form; every value
// equal to the loader's default is written back as the default, so a
// round trip does not pin values today's default keeps changing.
const readMetadataPush = (
  path: string,
  raw: unknown,
  notes: Notes
): MetadataPushConfig => {
  const data = asMapping(raw);
  notes.unknownKeys(path, data, ["mode", "window_ms", "parallel_stores"]);
  const push: MetadataPushConfig = { ...METADATA_PUSH_DEFAULTS };
  push.mode = notes.choice(
    `${path}.mode`,
    data.mode,
    METADATA_PUSH_MODES,
    METADATA_PUSH_DEFAULTS.mode
  );
  const window = asNumber(data.window_ms, METADATA_PUSH_DEFAULTS.window_ms);
  if (window < 0) {
    notes.add(
      `${path}.window_ms must be 0 or more, using ${METADATA_PUSH_DEFAULTS.window_ms}`
    );
  } else {
    push.window_ms = window;
  }
  push.parallel_stores = asBoolean(data.parallel_stores, push.parallel_stores);
  return push;
};

// Token renewal: a block, or just true or false.
const readTokenRotation = (
  path: string,
  raw: unknown,
  notes: Notes
): TokenRotationConfig => {
  const defaults = TOKEN_ROTATION_DEFAULTS;
  if (!isMapping(raw)) {
    return { ...defaults, enabled: asBoolean(raw, defaults.enabled) };
  }
  notes.unknownKeys(path, raw, ["enabled", "renew_days_before", "lifetime_days"]);
  return {
    enabled: asBoolean(raw.enabled, defaults.enabled),
    renew_days_before: yamlInt(raw.renew_days_before) ?? defaults.renew_days_before,
    lifetime_days: yamlInt(raw.lifetime_days) ?? defaults.lifetime_days,
  };
};

// One metadata store, as the primary ``metadata`` block or as an entry
// of ``metadata_mirrors``.
const readMetadataEntry = (
  path: string,
  raw: unknown,
  notes: Notes
): MetadataEntry => {
  const data = asMapping(raw);
  notes.unknownKeys(path, data, [
    "name",
    "type",
    "store",
    "github_repo",
    "gitlab_repo",
  ]);
  const entry = newMetadataEntry();
  entry.type = notes.choice(
    `${path}.type`,
    data.type,
    METADATA_TYPES,
    "pinned_message"
  );
  entry.store = asString(data.store).trim();
  const github = asMapping(data.github_repo);
  notes.unknownKeys(`${path}.github_repo`, github, [
    "repo",
    "commit",
    "access_token",
    "layout",
    "file_path",
    "squash_history_max_commits",
  ]);
  entry.github_repo = {
    repo: asString(github.repo),
    commit: asString(github.commit, "master"),
    access_token: asString(github.access_token),
    layout: notes.choice(
      `${path}.github_repo.layout`,
      github.layout,
      LAYOUTS,
      "tree"
    ),
    file_path: asString(github.file_path, GITLAB_DEFAULTS.file_path),
    squash_history_max_commits: asNumber(github.squash_history_max_commits, 0),
  };
  const gitlab = asMapping(data.gitlab_repo);
  notes.unknownKeys(`${path}.gitlab_repo`, gitlab, [
    "repo",
    "branch",
    "access_token",
    "base_url",
    "file_path",
    "layout",
    "blob_fetch_concurrency",
    "squash_history_max_commits",
    "token_rotation",
  ]);
  entry.gitlab_repo = {
    repo: asString(gitlab.repo),
    branch: asString(gitlab.branch, "master"),
    access_token: asString(gitlab.access_token),
    base_url: asString(gitlab.base_url, GITLAB_DEFAULTS.base_url),
    file_path: asString(gitlab.file_path, GITLAB_DEFAULTS.file_path),
    layout: notes.choice(
      `${path}.gitlab_repo.layout`,
      gitlab.layout,
      LAYOUTS,
      "tree"
    ),
    blob_fetch_concurrency: asNumber(
      gitlab.blob_fetch_concurrency,
      GITLAB_DEFAULTS.blob_fetch_concurrency
    ),
    squash_history_max_commits: asNumber(gitlab.squash_history_max_commits, 0),
    token_rotation: readTokenRotation(
      `${path}.gitlab_repo.token_rotation`,
      gitlab.token_rotation,
      notes
    ),
  };
  return entry;
};

const readMetadataMirrors = (
  path: string,
  raw: unknown,
  notes: Notes
): MetadataEntry[] => {
  if (raw === undefined) return [];
  if (!Array.isArray(raw)) {
    notes.add(`${path} must be a list; it was left out`);
    return [];
  }
  return raw.map((entry, index) =>
    readMetadataEntry(`${path}[${index}]`, entry, notes)
  );
};

// ``stores`` and ``filesystems`` as written today.
const readStoresAndFilesystems = (
  doc: Mapping,
  notes: Notes
): { stores: StoreConfig[]; filesystems: FilesystemConfig[] } => {
  const stores: StoreConfig[] = Object.entries(asMapping(doc.stores)).map(
    ([name, raw]) => {
      const data = asMapping(raw);
      notes.unknownKeys(`stores.${name}`, data, ["backend", "channel"]);
      return {
        name,
        backend: notes.choice(
          `stores.${name}.backend`,
          data.backend,
          ["telegram", "discord"] as const,
          "telegram"
        ),
        channel: asString(data.channel).trim(),
      };
    }
  );

  const filesystems: FilesystemConfig[] = Object.entries(
    asMapping(doc.filesystems)
  ).map(([name, raw]) => {
    const data = asMapping(raw);
    const path = `filesystems.${name}`;
    notes.unknownKeys(path, data, [
      "primary",
      "mirrors",
      "mode",
      "sync",
      "strict",
      "write_ack",
      "read_parallel",
      "read_sources",
      "allow_shared_store",
      "metadata",
      "metadata_mirrors",
      "metadata_push",
    ]);
    const fs = newFilesystem(name, asString(data.primary).trim());
    fs.mirrors = asList(data.mirrors);
    fs.mode = notes.choice(`${path}.mode`, data.mode, MIRROR_MODES, "auto");
    fs.strict = asBoolean(data.strict, false);
    fs.write_ack = notes.choice(
      `${path}.write_ack`,
      data.write_ack,
      WRITE_ACKS,
      "primary"
    );
    fs.read_parallel = asBoolean(data.read_parallel, false);
    fs.read_sources = asList(data.read_sources);
    fs.allow_shared_store = asBoolean(data.allow_shared_store, false);
    fs.metadata = readMetadataEntry(`${path}.metadata`, data.metadata, notes);
    fs.metadata_mirrors = readMetadataMirrors(
      `${path}.metadata_mirrors`,
      data.metadata_mirrors,
      notes
    );
    fs.metadata_push = readMetadataPush(
      `${path}.metadata_push`,
      data.metadata_push,
      notes
    );
    // Left out, sync is derived from the stores, as the loader does it.
    const derived: SyncMode =
      needsReupload(fs, stores) && !fs.strict ? "background" : "inline";
    fs.sync =
      data.sync === undefined
        ? derived
        : notes.choice(`${path}.sync`, data.sync, SYNC_MODES, derived);
    if (fs.strict && fs.sync !== "inline") {
      notes.add(
        `${path}: 'strict: true' requires 'sync: inline'; strict was turned off`
      );
      fs.strict = false;
    }
    if (fs.sync === "tee" && fs.write_ack === "cache") {
      notes.add(
        `${path}: 'sync: tee' cannot be combined with 'write_ack: cache'; write_ack was set to primary`
      );
      fs.write_ack = "primary";
    }
    if (fs.strict && fs.write_ack === "cache") {
      notes.add(
        `${path}: 'write_ack: cache' cannot be combined with 'strict: true'; write_ack was set to primary`
      );
      fs.write_ack = "primary";
    }
    return fs;
  });

  return { stores, filesystems };
};

// The tgfs layout: ``telegram.private_file_channel`` lists the primary
// channels, ``tgfs.metadata[<channel>]`` names each file system and
// ``telegram.redundancy.mirrors[<channel>]`` lists its mirrors.
const readLegacyStoresAndFilesystems = (
  telegram: Mapping,
  app: Mapping,
  notes: Notes
): { stores: StoreConfig[]; filesystems: FilesystemConfig[] } => {
  const channels = asList(telegram.private_file_channel);
  if (channels.length === 0) {
    notes.add(
      "telegram.private_file_channel is empty; the stores and file systems were left as they were"
    );
    const fresh = defaultConfig();
    return { stores: fresh.stores, filesystems: fresh.filesystems };
  }
  notes.add(
    "The tgfs layout (private_file_channel, metadata per channel, redundancy) was translated into stores and file systems"
  );

  const redundancy = asMapping(telegram.redundancy);
  notes.unknownKeys("telegram.redundancy", redundancy, [
    "mirrors",
    "mode",
    "strict",
  ]);
  const mirrorMap = asMapping(redundancy.mirrors);
  const redundancyMode = notes.choice(
    "telegram.redundancy.mode",
    redundancy.mode,
    ["forward", "reupload"] as const,
    "forward"
  );
  const strict = asBoolean(redundancy.strict, false);

  const stores: StoreConfig[] = [];
  const storeName = (channel: string): string => {
    const name = `tg-${channel}`;
    if (!stores.some((s) => s.name === name)) {
      stores.push({ name, backend: "telegram", channel });
    }
    return name;
  };

  const metadataMap = asMapping(app.metadata);
  // A very old single-channel config keeps ``metadata: {type, ...}``
  // without the channel key; it belongs to the only channel.
  const singleForm = "type" in metadataMap && channels.length === 1;
  const usedNames = new Set<string>();

  const filesystems = channels.map((channel) => {
    const meta = singleForm ? metadataMap : asMapping(metadataMap[channel]);
    if (!singleForm && !isMapping(metadataMap[channel])) {
      notes.add(`vulquantafs.metadata.${channel} is missing; the file system was named after the channel`);
    }
    let name = asString(meta.name, singleForm ? "default" : channel);
    if (usedNames.has(name)) name = `${name}-${channel}`;
    usedNames.add(name);
    const mirrors = asList(mirrorMap[channel]).filter((m) => m !== channel);
    const fs = newFilesystem(name, storeName(channel));
    fs.mirrors = mirrors.map(storeName);
    fs.mode = mirrors.length > 0 ? redundancyMode : "auto";
    fs.strict = mirrors.length > 0 && strict;
    // tgfs allowed a mirror to be another channel's primary; keep that
    // where it is in use.
    fs.allow_shared_store = mirrors.some((m) => channels.includes(m));
    fs.metadata = readMetadataEntry(`vulquantafs.metadata.${channel}`, meta, notes);
    // tgfs always mirrored inside the write. The form leaves the choice
    // to the loader, which copies a re-uploading mirror in the background.
    fs.sync = needsReupload(fs, stores) && !fs.strict ? "background" : "inline";
    if (fs.sync === "background") {
      notes.add(
        `filesystems.${name}: re-uploading mirrors are copied in the background now; tgfs mirrored inside the write`
      );
    }
    return fs;
  });

  return { stores, filesystems };
};

const readSftpRateLimit = (
  raw: unknown,
  fallback: SftpRateLimitConfig,
  notes: Notes
): SftpRateLimitConfig => {
  // `rate_limit: false` is short for `enabled: false`.
  if (!isMapping(raw)) return { ...fallback, enabled: asBoolean(raw, true) };
  const keys = Object.keys(SFTP_RATE_LIMIT_FIELDS) as (keyof typeof SFTP_RATE_LIMIT_FIELDS)[];
  notes.unknownKeys("vulquantafs.sftp.rate_limit", raw, ["enabled", ...keys]);
  const limit = { ...fallback, enabled: asBoolean(raw.enabled, true) };
  keys.forEach((key) => {
    if (raw[key] === undefined) return;
    const number = yamlNumber(raw[key]);
    if (number !== null) limit[key] = number;
    else
      notes.add(
        `vulquantafs.sftp.rate_limit.${key} is not a number, so the default ${fallback[key]} was filled in`
      );
  });
  return limit;
};

const readUsers = (raw: unknown, notes: Notes): UserConfig[] => {
  const users = Object.entries(asMapping(raw)).map(([username, value]) => {
    const data = asMapping(value);
    notes.unknownKeys(`vulquantafs.users.${username}`, data, ["password", "readonly", "admin"]);
    if (asBoolean(data.admin, false) && asBoolean(data.readonly, false)) {
      notes.add(
        `vulquantafs.users.${username}: admin together with readonly is refused by the server; admin was turned off`
      );
    }
    return {
      username,
      password: asString(data.password),
      readonly: asBoolean(data.readonly, false),
      // The server refuses admin with readonly; never carry it hidden.
      admin: asBoolean(data.admin, false) && !asBoolean(data.readonly, false),
    };
  });
  return users.length > 0
    ? users
    : [{ username: "", password: "", readonly: false, admin: false }];
};

const readTransfer = (
  raw: unknown,
  fallback: TransferConfig,
  notes: Notes
): TransferConfig => {
  if (!isMapping(raw)) return fallback;
  const keys = (Object.keys(fallback) as (keyof TransferConfig)[]).filter(
    (key) => key !== "enabled"
  );
  notes.unknownKeys("vulquantafs.transfer", raw, keys);
  const transfer: TransferConfig = { ...fallback, enabled: true };
  keys.forEach((key) => {
    transfer[key] = asNumber(raw[key], fallback[key]);
  });
  return transfer;
};

const readMemory = (raw: unknown, notes: Notes): MemoryLimitConfig => {
  const data = asMapping(raw);
  notes.unknownKeys("vulquantafs.memory", data, ["max_mb", "defer_timeout_s"]);
  // YAML null (read as a string by the failsafe schema) means "no budget".
  const raw_mb = data.max_mb;
  if (
    raw_mb === undefined ||
    raw_mb === null ||
    (typeof raw_mb === "string" && ["", "null", "~", "Null", "NULL"].includes(raw_mb.trim()))
  ) {
    return { enabled: false, max_mb: 1024 };
  }
  if (data.defer_timeout_s !== undefined) {
    notes.add("vulquantafs.memory.defer_timeout_s is not part of this form and was left out");
  }
  const maxMb = yamlInt(data.max_mb) ?? NaN;
  if (!Number.isInteger(maxMb) || maxMb < 64) {
    notes.add(
      `vulquantafs.memory.max_mb must be a whole number of at least 64; the budget was left out`
    );
    return { enabled: false, max_mb: 1024 };
  }
  return { enabled: true, max_mb: maxMb };
};

// The same spellings as Limit.parse in vulquantafs/bandwidth.py: 20,
// "20 Mbps" or "80%"; nothing or 0 is no limit. An unquoted number arrives as
// a PlainScalar and counts as YAML 1.1 reads it: 0100 is 64, "0100" is 100.
const readLimit = (
  raw: unknown,
  key: string,
  standard: BandwidthLimit,
  notes: Notes
): BandwidthLimit => {
  const text = (raw instanceof PlainScalar ? serverText(raw).text ?? "" : asString(raw)).trim();
  if (text === "") return standard;
  const match = /^(\d+(?:\.\d+)?)\s*(%|mbps|mbit\/s)?$/i.exec(text);
  const value = Number(match?.[1]);
  if (match && match[2] !== "%" && value === 0) return standard;
  const limit: BandwidthLimit = {
    unit: match?.[2] === "%" ? "percent" : "mbps",
    value,
  };
  if (!match || bandwidthLimitError(limit)) {
    notes.add(`${key} must be a speed like "20 Mbps" or a percentage like "80%"; it was left out`);
    return standard;
  }
  return limit;
};

const readBandwidth = (raw: unknown, notes: Notes, typed: unknown): BandwidthConfig => {
  const where = "vulquantafs.bandwidth";
  const data = asMapping(raw);
  const limits = asMapping(typed);
  const test = asMapping(data.speedtest);
  notes.unknownKeys(where, data, ["upload_limit", "download_limit", "speedtest"]);
  notes.unknownKeys(`${where}.speedtest`, test, ["enabled", "interval_hours"]);
  const standard = newBandwidth();
  const given = asString(test.interval_hours).trim();
  let hours = ["", "null", "~", "Null", "NULL"].includes(given)
    ? standard.interval_hours
    : yamlNumber(given) ?? NaN;
  if (intervalError(hours)) {
    notes.add(`${where}.speedtest.interval_hours must be 0 or a number from 0.25 to 8760; the default is used`);
    hours = standard.interval_hours;
  }
  const bandwidth: BandwidthConfig = {
    upload_limit: readLimit(limits.upload_limit, `${where}.upload_limit`, standard.upload_limit, notes),
    download_limit: readLimit(limits.download_limit, `${where}.download_limit`, standard.download_limit, notes),
    speedtest: asBoolean(test.enabled, true),
    interval_hours: hours,
  };
  if (percentWithoutTest(bandwidth)) {
    notes.add(`${where}: a limit in percent needs the speed test, which was switched on`);
    bandwidth.speedtest = true;
  }
  return bandwidth;
};

// Like Python's urllib.parse.unquote: decodes %XX (UTF-8, invalid bytes
// replaced) and leaves a malformed escape such as "%zz" as written.
const pyUnquote = (text: string): string =>
  text.replace(/(?:%[0-9a-fA-F]{2})+/g, (run) => {
    const bytes = new Uint8Array(run.length / 3);
    for (let i = 0; i < bytes.length; i++) bytes[i] = parseInt(run.slice(i * 3 + 1, i * 3 + 3), 16);
    return new TextDecoder("utf-8", { ignoreBOM: true }).decode(bytes);
  });

const readNetwork = (raw: unknown, notes: Notes, typed: unknown): NetworkConfig => {
  const network = asMapping(raw);
  // The same block read with unquoted scalars marked (see yaml-scalars.ts).
  const typedProxies = asMapping(asMapping(typed).proxies);
  notes.unknownKeys("network", network, ["enabled", "proxies"]);
  const result = Object.fromEntries(
    PROXY_SERVICES.map((s) => [s, newProxyEntry()])
  ) as NetworkConfig;
  if (!asBoolean(network.enabled, true)) {
    if (Object.keys(asMapping(network.proxies)).length > 0) {
      notes.add("network.enabled is off in this file; the proxies were left out");
    }
    return result;
  }
  const proxies = asMapping(network.proxies);
  notes.unknownKeys("network.proxies", proxies, [...PROXY_SERVICES]);
  PROXY_SERVICES.forEach((service) => {
    if (!isMapping(proxies[service])) return;
    const data = asMapping(proxies[service]);
    const path = `network.proxies.${service}`;
    notes.unknownKeys(path, data, [
      "url", "protocol", "host", "port", "username", "password", "kill_switch", "enabled",
    ]);
    const entry: ProxyEntry = { ...newProxyEntry() };
    let protocol = asString(data.protocol).trim().toLowerCase();
    let host = asString(data.host).trim();
    const typedHost = asMapping(typedProxies[service]).host;
    if (typedHost instanceof PlainScalar) {
      // An unquoted 0x7f000001 is "2130706433" on the server.
      host = (serverText(typedHost).text ?? "").trim();
    }
    // Same defaults as the server (vulquantafs/netproxy.py).
    const DEFAULT_PORT: Record<string, number> = {
      socks4: 1080, socks5: 1080, socks5h: 1080, http: 8080, https: 8080,
    };
    // Explicit ports follow the server's YAML integer rules (0100 is 64);
    // the protocol default applies only when there is no port at all.
    let port = DEFAULT_PORT[protocol] ?? 1080;
    if (data.port !== undefined && data.port !== null && asString(data.port).trim() !== "") {
      const explicit = yamlInt(data.port);
      if (explicit === null) {
        notes.add(`${path}.port '${asString(data.port)}' is not a whole number and was left out`);
        return;
      }
      port = explicit;
    }
    // A credential is the text the server ends up with: an unquoted 0123 is
    // "83" there, an unquoted null is no credential, a quoted '0123' stays.
    const typedEntry = asMapping(typedProxies[service]);
    let inexact = false;
    const credential = (key: "username" | "password"): string => {
      const typedValue = typedEntry[key];
      if (typedValue instanceof PlainScalar) {
        const resolved = serverText(typedValue);
        if (!resolved.exact) inexact = true;
        return resolved.text ?? "";
      }
      return asString(data[key]);
    };
    let username = credential("username");
    let password = credential("password");
    const url = asString(data.url).trim();
    if (url !== "") {
      try {
        const parsed = new URL(url);
        protocol = parsed.protocol.replace(":", "").toLowerCase();
        // IPv6 hosts come back as "[::1]"; the field holds the bare address.
        host = parsed.hostname.replace(/^\[(.*)\]$/, "$1");
        // URL.port is "" for the scheme's own default (http :80, https :443),
        // so read an explicit port from the text itself.
        const explicit = url.match(/^[a-z0-9+.-]+:\/\/[^/?#]*?:(\d+)(?:[/?#]|$)/i);
        // The server treats port 0 in a URL as "no port" (protocol default).
        const urlPort = explicit
          ? Number(explicit[1])
          : parsed.port !== ""
            ? Number(parsed.port)
            : 0;
        if (explicit && urlPort === 0) {
          // The server refuses an explicit :0, as in the structured form.
          notes.add(`${path}.url has port 0, which the server refuses; the proxy was left out`);
          return;
        }
        port = urlPort !== 0 ? urlPort : DEFAULT_PORT[protocol] ?? port;
        username = pyUnquote(parsed.username);
        password = pyUnquote(parsed.password);
      } catch {
        notes.add(`${path}.url could not be read and the proxy was left out`);
        return;
      }
    }
    const allowed = PROXY_PROTOCOLS[service] as readonly string[];
    if (!allowed.includes(protocol)) {
      notes.add(`${path}: protocol '${protocol}' is not usable here and the proxy was left out`);
      return;
    }
    if (inexact && url === "") {
      notes.add(
        `${path}: the username or password is an unquoted date or time, which the ` +
          "server reads differently; it was kept as written. Quote it to be sure."
      );
    }
    entry.protocol = protocol as ProxyEntry["protocol"];
    entry.host = host.replace(/^\[(.*)\]$/, "$1");
    if (entry.host.toLowerCase() === DOCKER_HOST_NAME) {
      entry.location = "docker_host";
      entry.host = "";
    }
    entry.port = port;
    entry.username = username;
    entry.password = password;
    entry.kill_switch = asBoolean(data.kill_switch, false);
    entry.enabled = asBoolean(data.enabled, true);
    result[service] = entry;
  });
  return result;
};

const readListing = (raw: unknown, notes: Notes): ListingConfig => {
  if (!isMapping(raw)) return { ...LISTING_DEFAULTS };
  notes.unknownKeys("vulquantafs.listing", raw, Object.keys(LISTING_DEFAULTS));
  return {
    stat_in_metadata: asBoolean(
      raw.stat_in_metadata,
      LISTING_DEFAULTS.stat_in_metadata
    ),
    validate_on_list: asBoolean(
      raw.validate_on_list,
      LISTING_DEFAULTS.validate_on_list
    ),
    message_cache_size: asNumber(
      raw.message_cache_size,
      LISTING_DEFAULTS.message_cache_size
    ),
  };
};

const readCache = (raw: unknown, notes: Notes): CacheConfig => {
  if (!isMapping(raw)) return { ...CACHE_DEFAULTS };
  notes.unknownKeys("vulquantafs.cache", raw, Object.keys(CACHE_DEFAULTS));
  const cache: Record<string, string | number | boolean> = {};
  (Object.keys(CACHE_DEFAULTS) as (keyof CacheConfig)[]).forEach((key) => {
    const fallback = CACHE_DEFAULTS[key];
    if (typeof fallback === "boolean") {
      cache[key] = asBoolean(raw[key], fallback);
    } else if (typeof fallback === "number") {
      cache[key] = asNumber(raw[key], fallback);
    } else {
      cache[key] = asString(raw[key], fallback);
    }
  });
  return cache as unknown as CacheConfig;
};

const readEncryption = (
  raw: unknown,
  fallback: EncryptionConfig,
  notes: Notes
): EncryptionConfig => {
  if (!isMapping(raw)) return fallback;
  notes.unknownKeys("vulquantafs.encryption", raw, [
    "enabled",
    "encrypt_names",
    "passphrase",
    "passphrase_env",
    "passphrase_file",
    "master_salt_file",
    "chunk_size",
  ]);
  const passphrase = asString(raw.passphrase);
  const passphraseEnv = asString(raw.passphrase_env);
  const passphraseFile = asString(raw.passphrase_file);
  // The one the server uses when the file has more than one.
  const source: PassphraseSource = passphraseEnv
    ? "passphrase_env"
    : passphraseFile
    ? "passphrase_file"
    : passphrase
    ? "passphrase"
    : "passphrase_env";
  return {
    enabled: asBoolean(raw.enabled, false),
    encrypt_names: asBoolean(raw.encrypt_names, false),
    passphrase_source: source,
    passphrase,
    passphrase_env: passphraseEnv || fallback.passphrase_env,
    passphrase_file: passphraseFile || fallback.passphrase_file,
    master_salt_file: asString(raw.master_salt_file, fallback.master_salt_file),
    chunk_size: asNumber(raw.chunk_size, fallback.chunk_size),
  };
};

const readDiscord = (
  raw: unknown,
  fallback: DiscordConfig,
  notes: Notes
): DiscordConfig => {
  if (!isMapping(raw)) return fallback;
  notes.unknownKeys("backends.discord", raw, [
    "bot_token",
    "bot_tokens",
    "max_file_size_bytes",
    "delete_messages_on_remove",
  ]);
  const tokens = asList(raw.bot_tokens);
  const single = asString(raw.bot_token).trim();
  if (single) tokens.unshift(single);
  return {
    enabled: true,
    bot_tokens: tokens.length > 0 ? tokens : [""],
    max_file_size_bytes: asNumber(
      raw.max_file_size_bytes,
      fallback.max_file_size_bytes
    ),
    delete_messages_on_remove: asBoolean(raw.delete_messages_on_remove, false),
  };
};

export const importConfig = (text: string): ImportedConfig => {
  const doc = yaml.load(text, { schema: yaml.FAILSAFE_SCHEMA });
  if (!isMapping(doc)) {
    throw new Error("The file does not hold a YAML mapping");
  }
  if ("services" in doc && !["vulquantafs", "tgdcfs", "tgfs"].some((key) => key in doc)) {
    throw new Error(
      'this is a docker compose file. Use the button "Load Existing docker-compose.yml" for it'
    );
  }
  const notes = new Notes();
  const config = defaultConfig();

  // The application block: ``vulquantafs``, or the block name the file
  // was written under before a rename (``tgdcfs``, then ``tgfs``).
  let app: Mapping;
  let appKey = "vulquantafs";
  if (isMapping(doc.vulquantafs)) {
    app = doc.vulquantafs;
    appKey = "vulquantafs";
  } else if (isMapping(doc.tgdcfs)) {
    app = doc.tgdcfs;
    appKey = "tgdcfs";
    notes.add("The top-level block 'tgdcfs' was read as 'vulquantafs'");
  } else if (isMapping(doc.tgfs)) {
    app = doc.tgfs;
    appKey = "tgfs";
    notes.add("The top-level block 'tgfs' was read as 'vulquantafs'");
  } else {
    throw new Error(
      "The configuration block 'vulquantafs' is missing " +
        "(configs saved as 'tgdcfs' or 'tgfs' are read automatically)"
    );
  }

  const legacyLayout = !("stores" in doc) && !("filesystems" in doc);
  const backends = asMapping(doc.backends);
  notes.unknownKeys("backends", backends, ["telegram", "discord"]);
  notes.unknownKeys("", doc, [
    "backends",
    "stores",
    "filesystems",
    "vulquantafs",
    "tgdcfs",
    "tgfs",
    "telegram",
    "network",
  ]);

  // Backend credentials: ``backends.telegram``, or top-level ``telegram``
  // in the tgfs layout.
  const telegramPath = isMapping(backends.telegram)
    ? "backends.telegram"
    : "telegram";
  const telegram = isMapping(backends.telegram)
    ? backends.telegram
    : isMapping(doc.telegram)
    ? doc.telegram
    : undefined;
  let withUserAccountUpload = false;
  let withUserAccountDownload = false;
  let withUserAccountPinned = false;
  // No Telegram block means a Discord-only deployment: the backend is off
  // in the form, as Discord is when its block is missing.
  config.telegram.enabled = telegram !== undefined;
  if (telegram) {
    notes.unknownKeys(telegramPath, telegram, [
      "api_id",
      "api_hash",
      "lib",
      "account",
      "bot",
      ...(legacyLayout ? ["private_file_channel", "redundancy"] : []),
    ]);
    config.telegram.api_id = asString(telegram.api_id).trim();
    config.telegram.api_hash = asString(telegram.api_hash).trim();
    config.telegram.lib = notes.choice(
      `${telegramPath}.lib`,
      telegram.lib,
      ["pyrogram", "telethon"] as const,
      "telethon"
    );
    const bot = asMapping(telegram.bot);
    notes.unknownKeys(`${telegramPath}.bot`, bot, [
      "token",
      "tokens",
      "session_file",
    ]);
    const tokens = asList(bot.tokens);
    const single = asString(bot.token).trim();
    if (single) tokens.unshift(single);
    config.telegram.bot = {
      session_file: asString(bot.session_file, "bot.session"),
      tokens: tokens.length > 0 ? tokens : [""],
    };
    if (isMapping(telegram.account)) {
      notes.unknownKeys(`${telegramPath}.account`, telegram.account, [
        "session_file",
        "used_to_upload",
        "used_to_download",
      ]);
      // Another file would mean logging in again.
      config.telegram.account.session_file =
        asString(telegram.account.session_file).trim() ||
        config.telegram.account.session_file;
      withUserAccountUpload = asBoolean(telegram.account.used_to_upload, false);
      withUserAccountDownload = asBoolean(
        telegram.account.used_to_download,
        false
      );
      withUserAccountPinned = !withUserAccountUpload && !withUserAccountDownload;
    }
  }

  config.discord = readDiscord(backends.discord, config.discord, notes);

  const { stores, filesystems } = legacyLayout
    ? readLegacyStoresAndFilesystems(telegram ?? {}, app, notes)
    : readStoresAndFilesystems(doc, notes);
  if (stores.length > 0) config.stores = stores;
  if (filesystems.length > 0) config.filesystems = filesystems;
  if (!legacyLayout && stores.length === 0) {
    notes.add("No stores were found; the form keeps its empty one");
  }

  notes.unknownKeys("vulquantafs", app, [
    "users",
    "jwt",
    "server",
    "sftp",
    "transfer",
    "encryption",
    "cache",
    "listing",
    "memory",
    "bandwidth",
    ...(legacyLayout ? ["metadata"] : []),
  ]);
  config.vulquantafs.users = readUsers(app.users, notes);

  const jwt = asMapping(app.jwt);
  notes.unknownKeys("vulquantafs.jwt", jwt, ["secret", "algorithm", "life"]);
  config.vulquantafs.jwt = {
    secret: asString(jwt.secret),
    algorithm: asString(jwt.algorithm, "HS256"),
    life: asNumber(jwt.life, 604800),
  };

  const server = asMapping(app.server);
  notes.unknownKeys("vulquantafs.server", server, ["host", "port"]);
  config.vulquantafs.server = {
    host: asString(server.host, config.vulquantafs.server.host),
    port: asNumber(server.port, config.vulquantafs.server.port),
  };

  if (isMapping(app.sftp)) {
    const sftp = app.sftp;
    notes.unknownKeys("vulquantafs.sftp", sftp, [
      "enabled",
      "host",
      "port",
      "host_key_file",
      "authorized_keys_dir",
      "upload_buffer_size_mb",
      "kex_algorithms",
      "classical_kex_fallback",
      "rate_limit",
    ]);
    const fallback = config.vulquantafs.sftp;
    config.vulquantafs.sftp = {
      enabled: asBoolean(sftp.enabled, false),
      host: asString(sftp.host, fallback.host),
      port: asNumber(sftp.port, fallback.port),
      host_key_file: asString(sftp.host_key_file, fallback.host_key_file),
      authorized_keys_dir: asString(sftp.authorized_keys_dir),
      upload_buffer_size_mb: asNumber(
        sftp.upload_buffer_size_mb,
        fallback.upload_buffer_size_mb
      ),
      kex_algorithms: asList(sftp.kex_algorithms).join(", "),
      classical_kex_fallback: asBoolean(sftp.classical_kex_fallback, true),
      rate_limit: readSftpRateLimit(sftp.rate_limit, fallback.rate_limit, notes),
    };
  }

  config.vulquantafs.transfer = readTransfer(
    app.transfer,
    config.vulquantafs.transfer,
    notes
  );
  config.vulquantafs.cache = readCache(app.cache, notes);
  config.vulquantafs.listing = readListing(app.listing, notes);
  config.vulquantafs.memory = readMemory(app.memory, notes);
  // The same document with its unquoted scalars marked (see yaml-scalars.ts).
  const typed = asMapping(yaml.load(text, { schema: PLAIN_SCALAR_SCHEMA }));
  config.vulquantafs.bandwidth = readBandwidth(
    app.bandwidth,
    notes,
    asMapping(typed[appKey]).bandwidth
  );
  config.network = readNetwork(
    doc.network,
    notes,
    typed.network
  );
  config.vulquantafs.encryption = readEncryption(
    app.encryption,
    config.vulquantafs.encryption,
    notes
  );

  return {
    config,
    withUserAccountUpload,
    withUserAccountDownload,
    withUserAccountPinned,
    notes: notes.lines,
  };
};
