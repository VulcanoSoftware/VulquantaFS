// Shared shapes of the config generator's form state.

import { EncryptionConfig } from "./components/EncryptionField";

export type Backend = "telegram" | "discord";

export interface StoreConfig {
  // Name used inside the config only; never reaches the metadata.
  name: string;
  backend: Backend;
  channel: string;
}

export type MetadataType = "pinned_message" | "github_repo" | "gitlab_repo";
// How a repository metadata store (GitHub or GitLab) keeps the tree:
// mirrored into the repository's own directory structure, or as one JSON
// document that is rewritten on every push (the pinned-message shape).
export type MetadataLayout = "tree" | "document";
export type MirrorMode = "auto" | "forward" | "reupload";
export type SyncMode = "inline" | "background" | "tee";
// When a write is answered: once the primary store has it, or once the
// local cache has it and a worker moves it into the stores (write-back).
export type WriteAck = "primary" | "cache";
// How a mutation reaches the metadata stores: coalesced merges the push
// requests of a burst (a folder deleted file by file) into one store
// write per window; inline hands every push straight to the stores.
export type MetadataPushMode = "coalesced" | "inline";

// How metadata mutations reach the metadata stores.
export interface MetadataPushConfig {
  mode: MetadataPushMode;
  // coalesced only: pushes that arrive within this many milliseconds
  // share one store write. 0 pushes at once, still merging concurrents.
  window_ms: number;
  // Write the primary and the mirrors at the same time instead of one
  // store after another: the write lasts as long as the slowest store.
  parallel_stores: boolean;
}

// The loader's defaults; a value equal to its default is left out of the
// YAML so the server's default keeps applying.
export const METADATA_PUSH_DEFAULTS: MetadataPushConfig = {
  mode: "coalesced",
  window_ms: 300,
  parallel_stores: true,
};

// One metadata store: the primary one or an entry of metadata_mirrors.
// Every field is kept on the form so switching the type never loses what
// was typed; only the fields of the chosen type reach the YAML.
export interface MetadataEntry {
  type: MetadataType;
  // pinned_message only: the store whose channel holds the pinned
  // document; empty means the file system's primary store. A pinned copy
  // in a Telegram store and one in a Discord store are two separate
  // metadata stores this way.
  store: string;
  github_repo: {
    repo: string;
    commit: string;
    access_token: string;
    layout: MetadataLayout;
    // document layout only: where the JSON document lives. The tree
    // layout uses it to find (and remove) a document left by an older
    // release or by the document layout.
    file_path: string;
    // Tree layout only: compact the commit history once it grows past
    // this many commits; 0 keeps it forever.
    squash_history_max_commits: number;
  };
  gitlab_repo: {
    repo: string;
    branch: string;
    access_token: string;
    base_url: string;
    file_path: string;
    layout: MetadataLayout;
    // Tree layout only: how many blobs a full-tree sync reads in
    // parallel; more is faster but bursts harder against the rate limit.
    blob_fetch_concurrency: number;
    // Tree layout only: compact the commit history once it grows past
    // this many commits; 0 keeps it forever.
    squash_history_max_commits: number;
    token_rotation: TokenRotationConfig;
  };
}

// Automatic renewal of the GitLab access token before it expires.
export interface TokenRotationConfig {
  enabled: boolean;
  renew_days_before: number;
  lifetime_days: number;
}

// The loader's defaults; only what differs reaches the YAML.
export const TOKEN_ROTATION_DEFAULTS: TokenRotationConfig = {
  enabled: true,
  renew_days_before: 30,
  lifetime_days: 365,
};

// What the loader accepts at most, for either number of days.
const TOKEN_ROTATION_MAX_DAYS = 36500;

export const isTokenRotationDays = (days: number): boolean =>
  Number.isInteger(days) && days >= 1 && days <= TOKEN_ROTATION_MAX_DAYS;

// Why the loader would refuse these settings; null when it would not.
export const tokenRotationError = (
  rotation: TokenRotationConfig
): string | null => {
  if (!rotation.enabled) return null;
  const days = [rotation.renew_days_before, rotation.lifetime_days];
  if (!days.every(isTokenRotationDays)) {
    return `token renewal needs whole numbers of days from 1 to ${TOKEN_ROTATION_MAX_DAYS}`;
  }
  if (rotation.lifetime_days <= rotation.renew_days_before) {
    return "a renewed token must be valid for longer than the number of days it is renewed in advance";
  }
  return null;
};

// The loader's defaults; base_url and file_path are left out of the YAML
// when they equal them.
export const GITLAB_DEFAULTS = {
  base_url: "https://gitlab.com",
  file_path: "metadata.json",
  blob_fetch_concurrency: 8,
};

export const newMetadataEntry = (): MetadataEntry => ({
  type: "pinned_message",
  store: "",
  github_repo: {
    repo: "",
    commit: "master",
    access_token: "",
    layout: "tree",
    file_path: GITLAB_DEFAULTS.file_path,
    squash_history_max_commits: 0,
  },
  gitlab_repo: {
    repo: "",
    branch: "master",
    access_token: "",
    base_url: GITLAB_DEFAULTS.base_url,
    file_path: GITLAB_DEFAULTS.file_path,
    layout: "tree",
    blob_fetch_concurrency: GITLAB_DEFAULTS.blob_fetch_concurrency,
    squash_history_max_commits: 0,
    token_rotation: { ...TOKEN_ROTATION_DEFAULTS },
  },
});

export interface FilesystemConfig {
  name: string;
  primary: string;
  mirrors: string[];
  mode: MirrorMode;
  sync: SyncMode;
  strict: boolean;
  write_ack: WriteAck;
  // Multi-source reads: spread one download over every store that holds
  // the version; read_sources limits the stores that take part.
  read_parallel: boolean;
  read_sources: string[];
  allow_shared_store: boolean;
  // The metadata stores form a redundancy set of their own: the primary
  // metadata store plus every mirror holds a full copy of the directory
  // tree, and a read fails over to the next one when a store fails.
  metadata: MetadataEntry;
  metadata_mirrors: MetadataEntry[];
  // How mutations reach those stores: coalesced (default), inline, and
  // whether the stores are written in parallel.
  metadata_push: MetadataPushConfig;
}

export interface DiscordConfig {
  enabled: boolean;
  bot_tokens: string[];
  max_file_size_bytes: number;
  delete_messages_on_remove: boolean;
}

export interface UserConfig {
  username: string;
  password: string;
  readonly: boolean;
  // May use the /outage admin page; the server refuses admin together with
  // readonly.
  admin: boolean;
}

export const PROXY_SERVICES = ["telegram", "discord", "github", "gitlab"] as const;
export type ProxyService = (typeof PROXY_SERVICES)[number];
export type ProxyProtocol = "socks4" | "socks5" | "socks5h" | "http" | "https";

// Where the proxy runs, seen from VulquantaFS in its container. UI only:
// "docker_host" writes host.docker.internal as the proxy host and adds the
// host-gateway mapping to the generated docker command.
export type ProxyLocation = "container" | "docker_host";

export const DOCKER_HOST_NAME = "host.docker.internal";

export interface ProxyEntry {
  enabled: boolean;
  location: ProxyLocation;
  protocol: ProxyProtocol;
  host: string;
  port: number;
  username: string;
  password: string;
  // On: refuse to start when the proxy is unreachable. Off: that service
  // goes direct (with a warning).
  kill_switch: boolean;
}

export type NetworkConfig = Record<ProxyService, ProxyEntry>;

// Telegram and Discord cannot use an https:// proxy.
export const PROXY_PROTOCOLS: Record<ProxyService, ProxyProtocol[]> = {
  telegram: ["socks4", "socks5", "socks5h", "http"],
  discord: ["socks4", "socks5", "socks5h", "http"],
  github: ["socks4", "socks5", "socks5h", "http", "https"],
  gitlab: ["socks4", "socks5", "socks5h", "http", "https"],
};

export const newProxyEntry = (): ProxyEntry => ({
  enabled: false,
  location: "container",
  protocol: "socks5h",
  host: "",
  port: 1080,
  username: "",
  password: "",
  kill_switch: true,
});

export interface MemoryLimitConfig {
  // UI only: off writes no memory block (no soft RAM budget).
  enabled: boolean;
  max_mb: number;
}

// "none" writes no limit; the number is kept for when it is chosen again.
export type BandwidthUnit = "none" | "mbps" | "percent";

export interface BandwidthLimit {
  unit: BandwidthUnit;
  value: number;
}

export interface BandwidthConfig {
  upload_limit: BandwidthLimit;
  download_limit: BandwidthLimit;
  speedtest: boolean;
  interval_hours: number;
}

// The defaults of the server (vulquantafs/bandwidth.py).
export const newBandwidth = (): BandwidthConfig => ({
  upload_limit: { unit: "none", value: 20 },
  download_limit: { unit: "none", value: 80 },
  speedtest: true,
  interval_hours: 12,
});

// What the server refuses, in the words of the form.
export const bandwidthLimitError = (limit: BandwidthLimit): string | null => {
  const { unit, value } = limit;
  if (unit === "mbps" && !(value >= 1 && value <= 1e6)) {
    return "A number of at least 1";
  }
  if (unit === "percent" && !(value >= 1 && value <= 100)) {
    return "A number from 1 to 100";
  }
  return null;
};

export const intervalError = (hours: number): string | null =>
  hours === 0 || (hours >= 0.25 && hours <= 8760)
    ? null
    : "0, or a number from 0.25 to 8760";

export const percentWithoutTest = (bandwidth: BandwidthConfig): boolean =>
  !bandwidth.speedtest &&
  [bandwidth.upload_limit, bandwidth.download_limit].some(
    (limit) => limit.unit === "percent"
  );

export const bandwidthError = (bandwidth: BandwidthConfig): string | null => {
  const upload = bandwidthLimitError(bandwidth.upload_limit);
  if (upload) return `Maximum upload speed: ${upload}.`;
  const download = bandwidthLimitError(bandwidth.download_limit);
  if (download) return `Maximum download speed: ${download}.`;
  if (percentWithoutTest(bandwidth)) {
    return "A limit in percent needs the speed test.";
  }
  const interval = bandwidth.speedtest
    ? intervalError(bandwidth.interval_hours)
    : null;
  return interval ? `Hours between two speed tests: ${interval}.` : null;
};

// The ``bandwidth`` block, with only what differs from the defaults.
export const bandwidthBlock = (bandwidth: BandwidthConfig) => {
  const limit = (key: "upload_limit" | "download_limit") => {
    const { unit, value } = bandwidth[key];
    if (unit === "none") return {};
    return { [key]: unit === "percent" ? `${value}%` : `${value} Mbps` };
  };
  const test = {
    ...(bandwidth.speedtest ? {} : { enabled: false }),
    ...(bandwidth.speedtest &&
    bandwidth.interval_hours !== newBandwidth().interval_hours
      ? { interval_hours: bandwidth.interval_hours }
      : {}),
  };
  const block = {
    ...limit("upload_limit"),
    ...limit("download_limit"),
    ...(Object.keys(test).length ? { speedtest: test } : {}),
  };
  return Object.keys(block).length ? { bandwidth: block } : {};
};

export interface SftpRateLimitConfig {
  enabled: boolean;
  max_attempts_per_ip: number;
  max_attempts_per_user: number;
  initial_backoff_s: number;
  max_backoff_s: number;
  lockout_s: number;
  forget_failures_after_s: number;
}

// The defaults of the server (SFTPRateLimitConfig in vulquantafs/config.py).
export const SFTP_RATE_LIMIT_FIELDS = {
  max_attempts_per_ip: 20,
  max_attempts_per_user: 10,
  initial_backoff_s: 1,
  max_backoff_s: 30,
  lockout_s: 900,
  forget_failures_after_s: 900,
};

export const splitAlgorithms = (text: string): string[] =>
  text.split(/[\s,]+/).filter((name) => name !== "");

// What the server would refuse to start with, or null.
export const sftpSecurityError = (sftp: SftpConfig): string | null => {
  if (!sftp.enabled) return null;
  const algorithms = splitAlgorithms(sftp.kex_algorithms);
  if (
    !sftp.classical_kex_fallback &&
    algorithms.length > 0 &&
    !algorithms.some((name) => /^(mlkem|sntrup)/.test(name))
  ) {
    return "Without the fallback, the list needs a post-quantum key exchange algorithm.";
  }
  return sftp.rate_limit.enabled ? rateLimitError(sftp.rate_limit) : null;
};

// The server checks the numbers, also of a limit that is turned off.
export const rateLimitError = (limit: SftpRateLimitConfig): string | null => {
  const counts = [limit.max_attempts_per_ip, limit.max_attempts_per_user];
  const seconds = [
    limit.initial_backoff_s,
    limit.max_backoff_s,
    limit.lockout_s,
    limit.forget_failures_after_s,
  ];
  if (
    !counts.every((n) => Number.isInteger(n)) ||
    ![...counts, ...seconds].every((n) => n >= 0 && n < 1e9)
  ) {
    return "The limits must be numbers of 0 or more, and the wrong passwords whole numbers.";
  }
  if (limit.max_backoff_s < limit.initial_backoff_s) {
    return "The longest wait must not be shorter than the first wait.";
  }
  return null;
};

export interface SftpConfig {
  enabled: boolean;
  host: string;
  port: number;
  host_key_file: string;
  authorized_keys_dir: string;
  upload_buffer_size_mb: number;
  // Separated by commas; empty leaves the choice to the server.
  kex_algorithms: string;
  classical_kex_fallback: boolean;
  rate_limit: SftpRateLimitConfig;
}

export interface CacheConfig {
  enabled: boolean;
  dir: string;
  max_size_mb: number;
  max_files: number;
  max_file_size_mb: number;
  block_kb: number;
  stage_uploads: boolean;
  keep_for_reads: boolean;
  min_free_mb: number;
  max_age_hours: number;
  target_fill_percent: number;
}

// The loader's defaults; a value equal to its default is left out of the
// YAML so the server's default keeps applying.
export const CACHE_DEFAULTS: CacheConfig = {
  enabled: false,
  dir: "cache",
  max_size_mb: 20480,
  max_files: 0,
  max_file_size_mb: 4096,
  block_kb: 4096,
  stage_uploads: true,
  keep_for_reads: true,
  min_free_mb: 1024,
  max_age_hours: 0,
  target_fill_percent: 90,
};

export interface ListingConfig {
  stat_in_metadata: boolean;
  validate_on_list: boolean;
  message_cache_size: number;
}

// The loader's defaults; the block is written only with the values that
// differ from them.
export const LISTING_DEFAULTS: ListingConfig = {
  stat_in_metadata: false,
  validate_on_list: true,
  message_cache_size: 1024,
};

export interface TransferConfig {
  // UI only: when off, no transfer block is written at all and the
  // application falls back to its own defaults.
  enabled: boolean;
  upload_workers_small: number;
  upload_workers_big: number;
  upload_part_size_kb: number;
  download_piece_size_kb: number;
  download_pieces_in_flight: number;
  parallel_download_threshold_mb: number;
  connection_pool_size: number;
  chunk_cache_mb: number;
  chunk_cache_readahead: number;
  chunk_cache_block_kb: number;
  // sync: tee buffers this much per mirror between the primary's reads
  // of the upload stream and the mirror's upload.
  tee_buffer_mb: number;
}

export interface ConfigData {
  telegram: {
    // UI only: off leaves the whole backends.telegram block out.
    enabled: boolean;
    api_id: string;
    api_hash: string;
    lib: "pyrogram" | "telethon";
    account: {
      session_file: string;
    };
    bot: {
      session_file: string;
      tokens: string[];
    };
  };
  discord: DiscordConfig;
  stores: StoreConfig[];
  filesystems: FilesystemConfig[];
  vulquantafs: {
    users: UserConfig[];
    jwt: {
      secret: string;
      algorithm: string;
      life: number;
    };
    server: {
      host: string;
      port: number;
    };
    sftp: SftpConfig;
    transfer: TransferConfig;
    encryption: EncryptionConfig;
    cache: CacheConfig;
    listing: ListingConfig;
    memory: MemoryLimitConfig;
    bandwidth: BandwidthConfig;
  };
  network: NetworkConfig;
}

export const newFilesystem = (
  name: string,
  primary: string
): FilesystemConfig => ({
  name,
  primary,
  mirrors: [],
  mode: "auto",
  sync: "inline",
  strict: false,
  write_ack: "primary",
  read_parallel: false,
  read_sources: [],
  allow_shared_store: false,
  metadata: newMetadataEntry(),
  metadata_mirrors: [],
  metadata_push: { ...METADATA_PUSH_DEFAULTS },
});

// The form as it opens: one Telegram store, one file system on it, and
// the loader's defaults everywhere else. A fresh object every time, so a
// loaded config never shares nested state with the initial one.
export const defaultConfig = (): ConfigData => ({
  telegram: {
    enabled: true,
    api_id: "",
    api_hash: "",
    lib: "telethon",
    account: {
      session_file: "account.session",
    },
    bot: {
      session_file: "bot.session",
      tokens: [""],
    },
  },
  discord: {
    enabled: false,
    bot_tokens: [""],
    max_file_size_bytes: 10000000,
    delete_messages_on_remove: false,
  },
  stores: [{ name: "tg-main", backend: "telegram", channel: "" }],
  filesystems: [newFilesystem("default", "tg-main")],
  vulquantafs: {
    users: [
      {
        username: "user",
        password: "password",
        readonly: false,
        admin: false,
      },
    ],
    jwt: {
      secret: "",
      algorithm: "HS256",
      life: 604800,
    },
    server: {
      host: "0.0.0.0",
      port: 1900,
    },
    sftp: {
      enabled: false,
      host: "0.0.0.0",
      port: 2222,
      host_key_file: "sftp_host_key",
      authorized_keys_dir: "",
      upload_buffer_size_mb: 64,
      kex_algorithms: "",
      classical_kex_fallback: true,
      rate_limit: { enabled: true, ...SFTP_RATE_LIMIT_FIELDS },
    },
    cache: { ...CACHE_DEFAULTS },
    listing: { ...LISTING_DEFAULTS },
    memory: { enabled: false, max_mb: 1024 },
    bandwidth: newBandwidth(),
    transfer: {
      enabled: false,
      upload_workers_small: 3,
      upload_workers_big: 8,
      upload_part_size_kb: 512,
      download_piece_size_kb: 4096,
      download_pieces_in_flight: 4,
      parallel_download_threshold_mb: 10,
      connection_pool_size: 1,
      chunk_cache_mb: 0,
      chunk_cache_readahead: 2,
      chunk_cache_block_kb: 1024,
      tee_buffer_mb: 64,
    },
    encryption: {
      enabled: false,
      encrypt_names: false,
      passphrase_source: "passphrase_env",
      passphrase: "",
      passphrase_env: "VULQUANTAFS_MASTER_PASSPHRASE",
      passphrase_file: "secrets/master.passphrase",
      master_salt_file: "master.salt",
      chunk_size: 65536,
    },
  },
  network: {
    telegram: newProxyEntry(),
    discord: newProxyEntry(),
    github: newProxyEntry(),
    gitlab: newProxyEntry(),
  },
});

export const isValidDirectoryName = (name: string): boolean => {
  // Valid directory name: no / \ : * ? " < > | and not . or ..
  const invalidChars = /[\/\\:*?"<>|]/;
  return (
    !invalidChars.test(name) &&
    name !== "." &&
    name !== ".." &&
    name.trim().length > 0
  );
};

export const isValidStoreName = (name: string): boolean =>
  /^[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(name);

// Whether some mirror of the file system can only be filled by
// re-uploading the bytes: another backend, Discord on either side (no
// server-side copy) or an explicit re-upload mode. Mirrors the loader's
// rule for the default sync mode.
export const needsReupload = (
  filesystem: FilesystemConfig,
  stores: StoreConfig[]
): boolean => {
  if (filesystem.mirrors.length === 0) return false;
  if (filesystem.mode === "reupload") return true;
  const primary = stores.find((s) => s.name === filesystem.primary);
  if (!primary) return false;
  return filesystem.mirrors.some((name) => {
    const store = stores.find((s) => s.name === name);
    return (
      store !== undefined &&
      (store.backend === "discord" || store.backend !== primary.backend)
    );
  });
};
