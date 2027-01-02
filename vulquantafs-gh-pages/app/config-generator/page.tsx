"use client";

import { Add, BugReport, ContentCopy, Download, Refresh } from "@mui/icons-material";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Card,
  CardContent,
  Checkbox,
  Container,
  Divider,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Typography,
} from "@mui/material";
import yaml from "js-yaml";
import { useCallback, useEffect, useRef, useState } from "react";
import { Prism as SyntaxHighlighter } from "react-syntax-highlighter";
import { vscDarkPlus } from "react-syntax-highlighter/dist/esm/styles/prism";
import { DOCKERHUB_IMAGE, GHCR_IMAGE } from "../lib/coordinates";
import { copyText } from "../lib/copy-text";
import { ColumnResizeHandle } from "../appearance/ColumnResizeHandle";
import { CustomizePanel } from "../appearance/CustomizePanel";
import { DEFAULT_SETTINGS, useAppearance } from "../appearance/AppearanceProvider";
import { BotTokenField } from "./components/BotTokenField";
import { ConfigTextField } from "./components/ConfigTextField";
import { DockerRunPanel } from "./components/DockerRunPanel";
import {
  EncryptionConfig,
  EncryptionField,
} from "./components/EncryptionField";
import { Explained, ShowAllHelp } from "./components/Explained";
import { FieldRow } from "./components/FieldRow";
import { FilesystemField } from "./components/FilesystemField";
import { FormSection } from "./components/FormSection";
import { LoadFileButton } from "./components/LoadFileButton";
import { NetworkField } from "./components/NetworkField";
import { PYYAML_DUMP_SCHEMA } from "./yaml-scalars";
import { SectionIntro } from "./components/SectionIntro";
import { BandwidthField } from "./components/BandwidthField";
import { SftpSecurityField } from "./components/SftpSecurityField";
import { StartHere } from "./components/StartHere";
import { StoreField } from "./components/StoreField";
import { UserField } from "./components/UserField";
import { importConfig } from "./config-import";
import { usePasswordHashes } from "./password-hash";
import { redactSecrets } from "./redact";
import {
  CACHE_DEFAULTS,
  CacheConfig,
  ConfigData,
  DiscordConfig,
  FilesystemConfig,
  LISTING_DEFAULTS,
  ListingConfig,
  DOCKER_HOST_NAME,
  BandwidthConfig,
  MemoryLimitConfig,
  bandwidthBlock,
  bandwidthError,
  NetworkConfig,
  ProxyService,
  SFTP_RATE_LIMIT_FIELDS,
  SftpConfig,
  SftpRateLimitConfig,
  StoreConfig,
  SyncMode,
  TransferConfig,
  UserConfig,
  defaultConfig,
  rateLimitError,
  sftpSecurityError,
  splitAlgorithms,
  isValidDirectoryName,
  isValidStoreName,
  needsReupload,
  newFilesystem,
  newMetadataEntry,
  GITLAB_DEFAULTS,
  TOKEN_ROTATION_DEFAULTS,
  TokenRotationConfig,
  isTokenRotationDays,
  tokenRotationError,
  METADATA_PUSH_DEFAULTS,
  MetadataEntry,
  MetadataPushConfig,
} from "./types";

// Type-safe path mapping for updateConfig
type ConfigUpdatePaths = {
  "telegram.enabled": boolean;
  "telegram.api_id": string;
  "telegram.api_hash": string;
  "telegram.lib": "pyrogram" | "telethon";
  "telegram.bot.tokens": string[];
  discord: DiscordConfig;
  stores: StoreConfig[];
  filesystems: FilesystemConfig[];
  "vulquantafs.users": UserConfig[];
  "vulquantafs.memory": MemoryLimitConfig;
  "vulquantafs.bandwidth": BandwidthConfig;
  network: NetworkConfig;
  "vulquantafs.jwt.secret": string;
  "vulquantafs.jwt.algorithm": string;
  "vulquantafs.jwt.life": number;
  "vulquantafs.server.host": string;
  "vulquantafs.server.port": number;
  "vulquantafs.sftp": SftpConfig;
  "vulquantafs.transfer": TransferConfig;
  "vulquantafs.encryption": EncryptionConfig;
  "vulquantafs.cache": CacheConfig;
  "vulquantafs.listing": ListingConfig;
};

// One metadata store as it reaches the YAML: only the fields of the
// chosen type, and the GitLab base_url/file_path only when they differ
// from the loader's defaults.
type MetadataEntryYaml = {
  type: string;
  store?: string;
  github_repo?: {
    repo: string;
    commit: string;
    access_token: string;
    layout?: string;
    file_path?: string;
    squash_history_max_commits?: number;
  };
  gitlab_repo?: {
    repo: string;
    branch: string;
    access_token: string;
    base_url?: string;
    file_path?: string;
    layout?: string;
    blob_fetch_concurrency?: number;
    squash_history_max_commits?: number;
    token_rotation?: Partial<TokenRotationConfig>;
  };
};

// One metadata_push block as it reaches the YAML, or nothing when every
// value equals the loader's default.
type MetadataPushYaml = {
  mode?: string;
  window_ms?: number;
  parallel_stores?: boolean;
};

const metadataPushYaml = (push: MetadataPushConfig): MetadataPushYaml | undefined => {
  const yaml: MetadataPushYaml = {};
  if (push.mode !== METADATA_PUSH_DEFAULTS.mode) yaml.mode = push.mode;
  if (push.window_ms !== METADATA_PUSH_DEFAULTS.window_ms)
    yaml.window_ms = push.window_ms;
  if (push.parallel_stores !== METADATA_PUSH_DEFAULTS.parallel_stores)
    yaml.parallel_stores = push.parallel_stores;
  return Object.keys(yaml).length > 0 ? yaml : undefined;
};

// Turned off is always spelled out: the server renews tokens by default. The
// days are kept for when it is turned on again, except a number the loader
// refuses: while it is off, the form does not ask to correct that.
const tokenRotationYaml = (
  rotation: TokenRotationConfig
): { token_rotation?: Partial<TokenRotationConfig> } => {
  const yaml: Partial<TokenRotationConfig> = {};
  if (!rotation.enabled) yaml.enabled = false;
  for (const key of ["renew_days_before", "lifetime_days"] as const) {
    const days = rotation[key];
    if (days === TOKEN_ROTATION_DEFAULTS[key]) continue;
    if (rotation.enabled || isTokenRotationDays(days)) yaml[key] = days;
  }
  return Object.keys(yaml).length > 0 ? { token_rotation: yaml } : {};
};

const metadataEntryYaml = (entry: MetadataEntry): MetadataEntryYaml => {
  const yaml: MetadataEntryYaml = { type: entry.type };
  if (entry.type === "pinned_message" && entry.store.trim() !== "") {
    yaml.store = entry.store.trim();
  }
  if (entry.type === "github_repo") {
    const filePath = entry.github_repo.file_path.trim();
    yaml.github_repo = {
      repo: entry.github_repo.repo.trim(),
      commit: entry.github_repo.commit.trim(),
      access_token: entry.github_repo.access_token.trim(),
      // The tree layout is the loader's default; only the document
      // layout has to be spelled out.
      ...(entry.github_repo.layout === "document"
        ? { layout: entry.github_repo.layout }
        : {}),
      ...(filePath !== "" && filePath !== GITLAB_DEFAULTS.file_path
        ? { file_path: filePath }
        : {}),
      ...(entry.github_repo.layout === "tree" &&
      entry.github_repo.squash_history_max_commits !== 0
        ? {
            squash_history_max_commits:
              entry.github_repo.squash_history_max_commits,
          }
        : {}),
    };
  }
  if (entry.type === "gitlab_repo") {
    const baseUrl = entry.gitlab_repo.base_url.trim();
    const filePath = entry.gitlab_repo.file_path.trim();
    yaml.gitlab_repo = {
      repo: entry.gitlab_repo.repo.trim(),
      branch: entry.gitlab_repo.branch.trim(),
      access_token: entry.gitlab_repo.access_token.trim(),
      ...(baseUrl !== "" && baseUrl !== GITLAB_DEFAULTS.base_url
        ? { base_url: baseUrl }
        : {}),
      ...(filePath !== "" && filePath !== GITLAB_DEFAULTS.file_path
        ? { file_path: filePath }
        : {}),
      ...(entry.gitlab_repo.layout === "document"
        ? { layout: entry.gitlab_repo.layout }
        : {}),
      ...(entry.gitlab_repo.layout === "tree" &&
      entry.gitlab_repo.blob_fetch_concurrency !==
        GITLAB_DEFAULTS.blob_fetch_concurrency
        ? { blob_fetch_concurrency: entry.gitlab_repo.blob_fetch_concurrency }
        : {}),
      ...(entry.gitlab_repo.layout === "tree" &&
      entry.gitlab_repo.squash_history_max_commits !== 0
        ? {
            squash_history_max_commits:
              entry.gitlab_repo.squash_history_max_commits,
          }
        : {}),
      ...tokenRotationYaml(entry.gitlab_repo.token_rotation),
    };
  }
  return yaml;
};

// What was pasted often has a space or a line break around it.
const filledIn = (tokens: string[]): string[] =>
  tokens.map((token) => token.trim()).filter((token) => token !== "");

// Names of the number fields that are empty: those are NaN.
const emptyNumbers = (value: unknown, key = ""): string[] => {
  if (typeof value === "number") return Number.isNaN(value) ? [key] : [];
  if (typeof value !== "object" || value === null) return [];
  return Object.entries(value).flatMap(([name, item]) => emptyNumbers(item, name));
};

// Signs the logins, so it has to be impossible to guess. 64 characters to
// choose from, so six random bits pick one evenly.
const generateRandomSecret = (): string => {
  const chars =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  return Array.from(
    crypto.getRandomValues(new Uint8Array(64)),
    (byte) => chars[byte & 63]
  ).join("");
};

export default function ConfigGenerator() {
  const { settings, mounted, setSidebarWidth } = useAppearance();
  const columnsRef = useRef<HTMLDivElement>(null);
  const [dragWidth, setDragWidth] = useState<number | null>(null);
  const sidebarWidth = mounted ? dragWidth ?? settings.sidebarWidth : 400;

  const [withUserAccountUpload, setWithUserAccountUpload] = useState(false);
  const [withUserAccountDownload, setWithUserAccountDownload] = useState(false);
  // Only a config that was loaded can have this: the bots find the pinned
  // message too, so there is no reason to start with it.
  const [withUserAccountPinned, setWithUserAccountPinned] = useState(false);
  const [offerAccountPinned, setOfferAccountPinned] = useState(false);

  const [config, setConfig] = useState<ConfigData>(defaultConfig);
  const [showAllHelp, setShowAllHelp] = useState(false);
  const passwords = usePasswordHashes(config.vulquantafs.users);
  // Outcome of the last "Load Existing config.yaml", shown above the form.
  const [importResult, setImportResult] = useState<{
    severity: "success" | "error";
    message: string;
    notes: string[];
  } | null>(null);

  const updateConfig = useCallback(
    <K extends keyof ConfigUpdatePaths>(
      path: K,
      value: ConfigUpdatePaths[K]
    ): void => {
      const newConfig = { ...config };

      if (path === "telegram.enabled") {
        newConfig.telegram.enabled = value as boolean;
      } else if (path === "telegram.api_id") {
        newConfig.telegram.api_id = value as string;
      } else if (path === "telegram.api_hash") {
        newConfig.telegram.api_hash = value as string;
      } else if (path === "telegram.lib") {
        newConfig.telegram.lib = value as "pyrogram" | "telethon";
      } else if (path === "telegram.bot.tokens") {
        newConfig.telegram.bot.tokens = value as string[];
      } else if (path === "discord") {
        newConfig.discord = value as DiscordConfig;
      } else if (path === "stores") {
        newConfig.stores = value as StoreConfig[];
      } else if (path === "filesystems") {
        newConfig.filesystems = value as FilesystemConfig[];
      } else if (path === "vulquantafs.users") {
        newConfig.vulquantafs.users = value as UserConfig[];
      } else if (path === "vulquantafs.jwt.secret") {
        newConfig.vulquantafs.jwt.secret = value as string;
      } else if (path === "vulquantafs.jwt.algorithm") {
        newConfig.vulquantafs.jwt.algorithm = value as string;
      } else if (path === "vulquantafs.jwt.life") {
        newConfig.vulquantafs.jwt.life = value as number;
      } else if (path === "vulquantafs.server.host") {
        newConfig.vulquantafs.server.host = value as string;
      } else if (path === "vulquantafs.server.port") {
        newConfig.vulquantafs.server.port = value as number;
      } else if (path === "vulquantafs.sftp") {
        newConfig.vulquantafs.sftp = value as SftpConfig;
      } else if (path === "vulquantafs.transfer") {
        newConfig.vulquantafs.transfer = value as TransferConfig;
      } else if (path === "vulquantafs.encryption") {
        newConfig.vulquantafs.encryption = value as EncryptionConfig;
      } else if (path === "vulquantafs.cache") {
        newConfig.vulquantafs.cache = value as CacheConfig;
      } else if (path === "vulquantafs.listing") {
        newConfig.vulquantafs.listing = value as ListingConfig;
      } else if (path === "vulquantafs.memory") {
        newConfig.vulquantafs.memory = value as MemoryLimitConfig;
      } else if (path === "vulquantafs.bandwidth") {
        newConfig.vulquantafs.bandwidth = value as BandwidthConfig;
      } else if (path === "network") {
        newConfig.network = value as NetworkConfig;
      }

      setConfig(newConfig);
    },
    [config]
  );

  // Generate JWT secret on client side only to avoid hydration mismatch
  useEffect(() => {
    if (config.vulquantafs.jwt.secret === "") {
      updateConfig("vulquantafs.jwt.secret", generateRandomSecret());
    }
  }, [config.vulquantafs.jwt.secret, updateConfig]);

  const loadConfig = (text: string) => {
    try {
      const imported = importConfig(text);
      setConfig(imported.config);
      setWithUserAccountUpload(imported.withUserAccountUpload);
      setWithUserAccountDownload(imported.withUserAccountDownload);
      setWithUserAccountPinned(imported.withUserAccountPinned);
      setOfferAccountPinned(imported.withUserAccountPinned);
      setImportResult({
        severity: "success",
        message:
          imported.notes.length === 0
            ? "The config was loaded into the form."
            : "The config was loaded into the form; a few things did not carry over:",
        notes: imported.notes,
      });
    } catch (err) {
      setImportResult({
        severity: "error",
        message: `The file could not be read as a config.yaml: ${
          err instanceof Error ? err.message : String(err)
        }`,
        notes: [],
      });
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  const telegramUsed = config.stores.some((s) => s.backend === "telegram");

  const addBotToken = () => {
    const newTokens = [...config.telegram.bot.tokens, ""];
    updateConfig("telegram.bot.tokens", newTokens);
  };

  const removeBotToken = (index: number) => {
    const newTokens = config.telegram.bot.tokens.filter((_, i) => i !== index);
    updateConfig("telegram.bot.tokens", newTokens);
  };

  const updateBotToken = (index: number, value: string) => {
    const newTokens = [...config.telegram.bot.tokens];
    newTokens[index] = value;
    updateConfig("telegram.bot.tokens", newTokens);
  };

  const updateDiscord = <K extends keyof DiscordConfig>(
    field: K,
    value: DiscordConfig[K]
  ) => {
    updateConfig("discord", { ...config.discord, [field]: value });
  };

  const updateDiscordToken = (index: number, value: string) => {
    const tokens = [...config.discord.bot_tokens];
    tokens[index] = value;
    updateDiscord("bot_tokens", tokens);
  };

  // -- stores ---------------------------------------------------------------

  const addStore = () => {
    updateConfig("stores", [
      ...config.stores,
      {
        name: `store-${config.stores.length + 1}`,
        backend:
          config.telegram.enabled || !config.discord.enabled
            ? "telegram"
            : "discord",
        channel: "",
      },
    ]);
  };

  const removeStore = (index: number) => {
    const removed = config.stores[index].name;
    const stores = config.stores.filter((_, i) => i !== index);
    // Drop references to the removed store.
    const filesystems = config.filesystems.map((fs) => ({
      ...fs,
      primary: fs.primary === removed ? "" : fs.primary,
      mirrors: fs.mirrors.filter((m) => m !== removed),
      read_sources: fs.read_sources.filter((m) => m !== removed),
    }));
    setConfig({ ...config, stores, filesystems });
  };

  const updateStore = (
    index: number,
    field: keyof StoreConfig,
    text: string
  ) => {
    // The file systems find a store by its exact name.
    const value = field === "name" ? text.trim() : text;
    const stores = [...config.stores];
    const oldName = stores[index].name;
    stores[index] = { ...stores[index], [field]: value };
    let filesystems = config.filesystems;
    if (field === "name" && oldName !== value) {
      // Keep file systems pointing at the renamed store, including the
      // pinned-message metadata stores that name one.
      filesystems = config.filesystems.map((fs) => ({
        ...fs,
        primary: fs.primary === oldName ? value : fs.primary,
        mirrors: fs.mirrors.map((m) => (m === oldName ? value : m)),
        read_sources: fs.read_sources.map((m) => (m === oldName ? value : m)),
        metadata:
          fs.metadata.store === oldName
            ? { ...fs.metadata, store: value }
            : fs.metadata,
        metadata_mirrors: fs.metadata_mirrors.map((m) =>
          m.store === oldName ? { ...m, store: value } : m
        ),
      }));
    }
    setConfig({ ...config, stores, filesystems });
  };

  const getStoreNameErrors = (index: number): string[] => {
    const errors: string[] = [];
    const name = config.stores[index].name.trim();
    if (!name) {
      errors.push("Store name is required");
      return errors;
    }
    if (!isValidStoreName(name)) {
      errors.push("Letters, digits, '-', '_' and '.' only");
    }
    if (
      config.stores.findIndex((s, i) => i !== index && s.name.trim() === name) !==
      -1
    ) {
      errors.push("Store names must be unique");
    }
    return errors;
  };

  const getStoreChannelErrors = (index: number): string[] => {
    const errors: string[] = [];
    const store = config.stores[index];
    const channel = store.channel.trim();
    if (!channel) {
      errors.push("Channel ID is required");
      return errors;
    }
    if (store.backend === "discord" && !/^\d+$/.test(channel)) {
      errors.push("Discord channel ids are numeric");
    }
    if (store.backend === "telegram" && !config.telegram.enabled) {
      errors.push("Enable the Telegram backend below");
    }
    if (store.backend === "discord" && !config.discord.enabled) {
      errors.push("Enable the Discord backend below");
    }
    if (
      config.stores.findIndex(
        (s, i) =>
          i !== index && s.backend === store.backend && s.channel.trim() === channel
      ) !== -1
    ) {
      errors.push("Another store uses this channel");
    }
    return errors;
  };

  // -- file systems ----------------------------------------------------------

  const addFilesystem = () => {
    updateConfig("filesystems", [
      ...config.filesystems,
      newFilesystem(`filesystem-${config.filesystems.length + 1}`, ""),
    ]);
  };

  const removeFilesystem = (index: number) => {
    updateConfig(
      "filesystems",
      config.filesystems.filter((_, i) => i !== index)
    );
  };

  const updateFilesystem = <K extends keyof FilesystemConfig>(
    index: number,
    field: K,
    value: FilesystemConfig[K]
  ) => {
    const filesystems = [...config.filesystems];
    const fs = { ...filesystems[index], [field]: value };
    if (field === "primary") {
      fs.mirrors = fs.mirrors.filter((m) => m !== value);
    }
    if (field === "primary" || field === "mirrors") {
      const held = [fs.primary, ...fs.mirrors];
      fs.read_sources = fs.read_sources.filter((m) => held.includes(m));
    }
    if (field === "sync" && value !== "inline") {
      fs.strict = false;
    }
    if (field === "sync" && value === "tee") {
      // Tee feeds the mirrors from the upload stream; write-back answers
      // before any store has the bytes, so the two exclude each other.
      fs.write_ack = "primary";
    }
    if (field === "write_ack" && value === "cache" && fs.sync === "tee") {
      fs.sync = "background";
    }
    if (field === "strict" && value === true) {
      // Strict promises the mirror copy when the write is answered;
      // write-back answers before any store has the bytes.
      fs.write_ack = "primary";
    }
    // Same default as the loader: a mirror that re-uploads must not hold
    // up the write. Only ever nudges towards background, never back.
    if (
      (field === "mirrors" || field === "primary" || field === "mode") &&
      fs.sync === "inline" &&
      !fs.strict &&
      needsReupload(fs, config.stores)
    ) {
      fs.sync = "background";
    }
    filesystems[index] = fs;
    updateConfig("filesystems", filesystems);
  };

  const updateFilesystemMetadata = (index: number, entry: MetadataEntry) => {
    const filesystems = [...config.filesystems];
    filesystems[index] = { ...filesystems[index], metadata: entry };
    updateConfig("filesystems", filesystems);
  };

  const updateFilesystemMetadataMirror = (
    index: number,
    mirrorIndex: number,
    entry: MetadataEntry
  ) => {
    const filesystems = [...config.filesystems];
    const mirrors = [...filesystems[index].metadata_mirrors];
    mirrors[mirrorIndex] = entry;
    filesystems[index] = { ...filesystems[index], metadata_mirrors: mirrors };
    updateConfig("filesystems", filesystems);
  };

  const addFilesystemMetadataMirror = (index: number) => {
    const filesystems = [...config.filesystems];
    filesystems[index] = {
      ...filesystems[index],
      metadata_mirrors: [
        ...filesystems[index].metadata_mirrors,
        newMetadataEntry(),
      ],
    };
    updateConfig("filesystems", filesystems);
  };

  const removeFilesystemMetadataMirror = (
    index: number,
    mirrorIndex: number
  ) => {
    const filesystems = [...config.filesystems];
    filesystems[index] = {
      ...filesystems[index],
      metadata_mirrors: filesystems[index].metadata_mirrors.filter(
        (_, i) => i !== mirrorIndex
      ),
    };
    updateConfig("filesystems", filesystems);
  };

  const getFilesystemNameErrors = (index: number): string[] => {
    const errors: string[] = [];
    const name = config.filesystems[index].name;
    if (!name.trim()) {
      errors.push("Name is required");
      return errors;
    }
    if (!isValidDirectoryName(name)) {
      errors.push('Invalid characters. Cannot contain: / \\ : * ? " < > |');
    }
    if (
      config.filesystems.findIndex(
        (fs, i) =>
          i !== index && fs.name.trim().toLowerCase() === name.trim().toLowerCase()
      ) !== -1
    ) {
      errors.push("File system names must be unique");
    }
    return errors;
  };

  const primaryOwner = (storeName: string, exceptIndex: number) =>
    config.filesystems.findIndex(
      (fs, i) => i !== exceptIndex && fs.primary === storeName
    );

  const getFilesystemPrimaryErrors = (index: number): string[] => {
    const fs = config.filesystems[index];
    if (!fs.primary || !config.stores.some((s) => s.name === fs.primary)) {
      return ["Pick a primary store"];
    }
    if (primaryOwner(fs.primary, index) !== -1) {
      return ["This store is already the primary of another file system"];
    }
    return [];
  };

  const filesystemNeedsSharedStore = (index: number): boolean =>
    config.filesystems[index].mirrors.some(
      (m) => primaryOwner(m, index) !== -1
    );

  const getFilesystemMirrorErrors = (index: number): string[] => {
    const fs = config.filesystems[index];
    const errors: string[] = [];
    if (filesystemNeedsSharedStore(index) && !fs.allow_shared_store) {
      errors.push(
        "A mirror is the primary of another file system; allow the shared store below or pick another mirror"
      );
    }
    return errors;
  };

  // The key the loader builds for one metadata store; two entries with the
  // same key would overwrite each other's writes.
  const metadataStoreKey = (entry: MetadataEntry, primaryName: string): string => {
    if (entry.type === "pinned_message") {
      return `pinned_message@${entry.store.trim() || primaryName}`;
    }
    if (entry.type === "github_repo") {
      return `github_repo@${entry.github_repo.repo.trim()}@${entry.github_repo.commit.trim()}`;
    }
    return `gitlab_repo@${entry.gitlab_repo.repo.trim()}@${entry.gitlab_repo.branch.trim()}`;
  };

  // The rules the loader enforces on the metadata stores of one file
  // system, checked live so an impossible combination is visible before
  // the config is generated.
  const getFilesystemMetadataErrors = (index: number): string[] => {
    const fs = config.filesystems[index];
    const errors: string[] = [];
    const primaryName = fs.primary.trim();
    const fsStores = [fs.primary, ...fs.mirrors];
    const seenPinned = new Set<string>();
    const seenKeys = new Set<string>();
    [fs.metadata, ...fs.metadata_mirrors].forEach((entry, i) => {
      const label = i === 0 ? "Primary metadata store" : `Metadata mirror ${i}`;
      if (entry.type === "pinned_message") {
        const target = entry.store.trim() || primaryName;
        if (primaryName !== "") {
          if (seenPinned.has(target)) {
            errors.push(
              `${label}: two pinned-message stores point at store '${target}'; a channel holds only one pinned message`
            );
          } else {
            seenPinned.add(target);
          }
          if (!fsStores.includes(target)) {
            errors.push(
              `${label}: store '${target}' is neither the primary nor a mirror of this file system`
            );
          }
        }
      }
      if (
        entry.type === "github_repo" &&
        (!entry.github_repo.repo.trim() || !entry.github_repo.access_token.trim())
      ) {
        errors.push(
          `${label}: the GitHub repository needs a repository and an access token`
        );
      }
      if (
        entry.type === "gitlab_repo" &&
        (!entry.gitlab_repo.repo.trim() || !entry.gitlab_repo.access_token.trim())
      ) {
        errors.push(
          `${label}: the GitLab repository needs a repository and an access token`
        );
      }
      if (entry.type === "gitlab_repo") {
        const rotationError = tokenRotationError(entry.gitlab_repo.token_rotation);
        if (rotationError !== null) errors.push(`${label}: ${rotationError}`);
      }
      const key = metadataStoreKey(entry, primaryName);
      if (seenKeys.has(key)) {
        errors.push(`${label}: metadata store '${key}' is listed twice`);
      } else {
        seenKeys.add(key);
      }
    });
    return errors;
  };

  const buildConfigForYaml = () => {
    const stores: {
      [name: string]: { backend: string; channel: string };
    } = {};
    config.stores
      .filter((s) => s.name.trim() !== "" && s.channel.trim() !== "")
      .forEach((s) => {
        stores[s.name.trim()] = { backend: s.backend, channel: s.channel.trim() };
      });

    const filesystems: {
      [name: string]: {
        primary: string;
        mirrors?: string[];
        mode?: string;
        sync?: string;
        strict?: boolean;
        write_ack?: string;
        read_parallel?: boolean;
        read_sources?: string[];
        allow_shared_store?: boolean;
        metadata: MetadataEntryYaml;
        metadata_mirrors?: MetadataEntryYaml[];
        metadata_push?: MetadataPushYaml;
      };
    } = {};
    config.filesystems
      .filter((fs) => fs.name.trim() !== "" && fs.primary in stores)
      .forEach((fs) => {
        const mirrors = fs.mirrors.filter((m) => m in stores && m !== fs.primary);
        // The loader derives sync from the stores when it is left out:
        // background as soon as a mirror re-uploads, inline otherwise.
        // Writing the same value would pin it, so a config generated today
        // would keep blocking uploads after the default changes; only a
        // choice that differs from the derived default is written.
        const derivedSync: SyncMode =
          needsReupload(fs, config.stores) && !fs.strict ? "background" : "inline";
        const writeBack =
          config.vulquantafs.cache.enabled && !fs.strict && fs.write_ack === "cache";
        const metadataMirrors = fs.metadata_mirrors.filter(
          (entry) =>
            entry.type !== "pinned_message" ||
            entry.store.trim() === "" ||
            entry.store.trim() in stores
        );
        filesystems[fs.name.trim()] = {
          primary: fs.primary,
          ...(mirrors.length > 0
            ? {
                mirrors,
                mode: fs.mode,
                ...(fs.sync !== derivedSync ? { sync: fs.sync } : {}),
                ...(fs.strict ? { strict: true } : {}),
                ...(fs.allow_shared_store ? { allow_shared_store: true } : {}),
                ...(fs.read_parallel ? { read_parallel: true } : {}),
                ...(fs.read_parallel && fs.read_sources.length > 0
                  ? {
                      read_sources: fs.read_sources.filter((s) =>
                        [fs.primary, ...mirrors].includes(s)
                      ),
                    }
                  : {}),
              }
            : {}),
          ...(writeBack ? { write_ack: "cache" } : {}),
          ...(metadataPushYaml(fs.metadata_push) !== undefined
            ? { metadata_push: metadataPushYaml(fs.metadata_push) }
            : {}),
          metadata: metadataEntryYaml(fs.metadata),
          // A pinned mirror naming a store that is gone from the config
          // would fail to load; dropped like a file mirror would be.
          ...(metadataMirrors.length > 0
            ? {
                metadata_mirrors: metadataMirrors.map(metadataEntryYaml),
              }
            : {}),
        };
      });

    const proxies = (Object.keys(config.network) as ProxyService[]).reduce(
      (acc, service) => {
        const entry = config.network[service];
        if (!entry.enabled) return acc;
        acc[service] = {
          protocol: entry.protocol,
          host:
            entry.location === "docker_host" ? DOCKER_HOST_NAME : entry.host.trim(),
          port: entry.port,
          ...(entry.username !== "" ? { username: entry.username } : {}),
          ...(entry.password !== "" ? { password: entry.password } : {}),
          kill_switch: entry.kill_switch,
        };
        return acc;
      },
      {} as Record<string, Record<string, unknown>>
    );

    const configForYaml = {
      ...(Object.keys(proxies).length ? { network: { proxies } } : {}),
      backends: {
        ...(config.telegram.enabled && telegramUsed
          ? {
              telegram: {
                api_id: config.telegram.api_id.trim(),
                api_hash: config.telegram.api_hash.trim(),
                lib: config.telegram.lib,
                ...(withUserAccountUpload ||
                withUserAccountDownload ||
                withUserAccountPinned
                  ? {
                      account: {
                        session_file: config.telegram.account.session_file,
                        used_to_upload: withUserAccountUpload,
                        used_to_download: withUserAccountDownload,
                      },
                    }
                  : {}),
                bot: {
                  session_file: config.telegram.bot.session_file,
                  tokens: filledIn(config.telegram.bot.tokens),
                },
              },
            }
          : {}),
        ...(config.discord.enabled
          ? {
              discord: {
                bot_tokens: filledIn(config.discord.bot_tokens),
                max_file_size_bytes: config.discord.max_file_size_bytes,
                delete_messages_on_remove:
                  config.discord.delete_messages_on_remove,
              },
            }
          : {}),
      },
      stores,
      filesystems,
      vulquantafs: {
        users: config.vulquantafs.users.reduce((acc, user) => {
          if (user.username.trim() !== "") {
            acc[user.username] = {
              password: passwords.passwordFor(user),
              ...(user.readonly ? { readonly: true } : {}),
              ...(user.admin && !user.readonly ? { admin: true } : {}),
            };
          }
          return acc;
        }, {} as {
          [key: string]: { password: string; readonly?: boolean; admin?: boolean };
        }),
        jwt: config.vulquantafs.jwt,
        server: config.vulquantafs.server,
        ...(() => {
          const sftp = config.vulquantafs.sftp;
          if (!sftp.enabled) return {};
          const block: {
            enabled: boolean;
            host: string;
            port: number;
            host_key_file: string;
            authorized_keys_dir?: string;
            upload_buffer_size_mb: number;
            kex_algorithms?: string[];
            classical_kex_fallback?: boolean;
            rate_limit?: Partial<SftpRateLimitConfig>;
          } = {
            enabled: true,
            host: sftp.host,
            port: sftp.port,
            host_key_file: sftp.host_key_file,
            upload_buffer_size_mb: sftp.upload_buffer_size_mb,
          };
          if (sftp.authorized_keys_dir.trim() !== "") {
            block.authorized_keys_dir = sftp.authorized_keys_dir.trim();
          }
          const algorithms = splitAlgorithms(sftp.kex_algorithms);
          if (algorithms.length > 0) block.kex_algorithms = algorithms;
          if (!sftp.classical_kex_fallback) block.classical_kex_fallback = false;
          // Only what differs from the server's defaults.
          const limit: Partial<SftpRateLimitConfig> = {};
          if (!sftp.rate_limit.enabled) limit.enabled = false;
          // Kept for when it is turned on again, unless the server would
          // refuse them.
          if (sftp.rate_limit.enabled || rateLimitError(sftp.rate_limit) === null) {
            (
              Object.keys(SFTP_RATE_LIMIT_FIELDS) as (keyof typeof SFTP_RATE_LIMIT_FIELDS)[]
            ).forEach((key) => {
              if (sftp.rate_limit[key] !== SFTP_RATE_LIMIT_FIELDS[key]) {
                limit[key] = sftp.rate_limit[key];
              }
            });
          }
          if (Object.keys(limit).length > 0) block.rate_limit = limit;
          return { sftp: block };
        })(),
        ...(() => {
          const transfer = config.vulquantafs.transfer;
          if (!transfer.enabled) return {};
          // "enabled" only drives this form; it is not a config key.
          const settings = { ...transfer } as Partial<TransferConfig>;
          delete settings.enabled;
          return { transfer: settings };
        })(),
        ...(() => {
          const cache = config.vulquantafs.cache;
          if (!cache.enabled) return {};
          // Only what differs from the loader's defaults, plus the switch.
          const block: Partial<CacheConfig> = { enabled: true };
          (Object.keys(CACHE_DEFAULTS) as (keyof CacheConfig)[]).forEach((key) => {
            if (key !== "enabled" && cache[key] !== CACHE_DEFAULTS[key]) {
              (block as Record<string, unknown>)[key] = cache[key];
            }
          });
          return { cache: block };
        })(),
        ...(() => {
          // Only what differs from the loader's defaults; no block at all
          // when nothing does.
          const listing = config.vulquantafs.listing;
          const block: Partial<ListingConfig> = {};
          (Object.keys(LISTING_DEFAULTS) as (keyof ListingConfig)[]).forEach(
            (key) => {
              if (listing[key] !== LISTING_DEFAULTS[key]) {
                (block as Record<string, unknown>)[key] = listing[key];
              }
            }
          );
          return Object.keys(block).length ? { listing: block } : {};
        })(),
        ...(() => {
          // A soft RAM budget; no block when it is off.
          const memory = config.vulquantafs.memory;
          if (!memory.enabled) return {};
          return { memory: { max_mb: memory.max_mb } };
        })(),
        ...bandwidthBlock(config.vulquantafs.bandwidth),
        encryption: (() => {
          const enc = config.vulquantafs.encryption;
          const block: {
            enabled: boolean;
            encrypt_names: boolean;
            passphrase?: string;
            passphrase_env?: string;
            passphrase_file?: string;
            master_salt_file: string;
            chunk_size: number;
          } = {
            enabled: enc.enabled,
            encrypt_names: enc.encrypt_names,
            master_salt_file: enc.master_salt_file,
            chunk_size: enc.chunk_size,
          };
          if (enc.enabled) {
            if (enc.passphrase_source === "passphrase") {
              block.passphrase = enc.passphrase;
            } else if (enc.passphrase_source === "passphrase_env") {
              block.passphrase_env = enc.passphrase_env;
            } else if (enc.passphrase_source === "passphrase_file") {
              block.passphrase_file = enc.passphrase_file;
            }
          }
          return block;
        })(),
      },
    };

    return configForYaml;
  };

  // The server then asks for a phone number and a code the first time.
  const needsAccountLogin =
    "account" in (buildConfigForYaml().backends.telegram ?? {});

  const generateYaml = () => yaml.dump(buildConfigForYaml(), { indent: 2, schema: PYYAML_DUMP_SCHEMA });

  // An enabled proxy without a host (or with a bad port) is never dropped
  // silently: that would export a config that connects directly. Export is
  // blocked until it is completed or turned off.
  // The same rules the server applies to a proxy (vulquantafs/netproxy.py).
  const incompleteProxies = (Object.keys(config.network) as ProxyService[]).filter(
    (service) => {
      const entry = config.network[service];
      return (
        entry.enabled &&
        ((entry.location === "container" && entry.host.trim() === "") ||
          !Number.isInteger(entry.port) ||
          entry.port < 1 ||
          entry.port > 65535 ||
          (entry.password !== "" && entry.username === "") ||
          (entry.protocol === "socks4" && entry.password !== ""))
      );
    }
  );
  // vulquantafs/utils/memlimit.py: an integer of at least 64.
  const memoryBudgetValid =
    !config.vulquantafs.memory.enabled ||
    // Safe integers only: 1e21 is an "integer" in JS but is written as
    // 1e+21, which the server reads as text.
    (Number.isSafeInteger(config.vulquantafs.memory.max_mb) &&
      config.vulquantafs.memory.max_mb >= 64);
  const internetError = bandwidthError(config.vulquantafs.bandwidth);
  const sftpError = sftpSecurityError(config.vulquantafs.sftp);
  // vulquantafs/config.py refuses these at startup.
  const renewalErrors = Array.from(
    new Set(
      config.filesystems
        .flatMap((fs) => [fs.metadata, ...fs.metadata_mirrors])
        .filter((entry) => entry.type === "gitlab_repo")
        .map((entry) => tokenRotationError(entry.gitlab_repo.token_rotation))
        .filter((error) => error !== null)
    )
  );
  const missingNumbers = Array.from(new Set(emptyNumbers(buildConfigForYaml())));
  const { server, sftp } = config.vulquantafs;
  const ports = [server.port, ...(sftp.enabled ? [sftp.port] : [])];
  const portError = ports.some((port) => port < 1 || port > 65535)
    ? "A port is a number from 1 to 65535."
    : sftp.enabled &&
        server.port === sftp.port &&
        (server.host === sftp.host ||
          [server.host, sftp.host].some((host) => /^(0\.0\.0\.0|::|)$/.test(host)))
      ? "The server and SFTP need a port of their own."
      : null;
  // The config can hold a name once, so one of them would be lost.
  const usernames = config.vulquantafs.users
    .map((user) => user.username)
    .filter((name) => name.trim() !== "");
  const doubleUser = usernames.find((name, i) => usernames.indexOf(name) !== i);
  const exportInvalid =
    missingNumbers.length > 0 ||
    portError !== null ||
    doubleUser !== undefined ||
    renewalErrors.length > 0 ||
    incompleteProxies.length > 0 ||
    !memoryBudgetValid ||
    sftpError !== null ||
    internetError !== null ||
    passwords.failed;
  const exportBlocked = exportInvalid || passwords.pending;

  const generateRedactedYaml = () =>
    yaml.dump(redactSecrets(buildConfigForYaml()), {
      indent: 2,
      schema: PYYAML_DUMP_SCHEMA,
    });

  const downloadFile = (name: string, yamlContent: string) => {
    const blob = new Blob([yamlContent], { type: "text/yaml" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  };

  const downloadConfig = () => {
    downloadFile("config.yaml", generateYaml());
  };

  const downloadRedactedConfig = () => {
    downloadFile("config.redacted.yaml", generateRedactedYaml());
  };

  const copyToClipboard = () => {
    const yamlContent = generateYaml();
    copyText(yamlContent);
  };

  const regenerateJwtSecret = () => {
    updateConfig("vulquantafs.jwt.secret", generateRandomSecret());
  };

  const addUser = () => {
    const newUsers = [
      ...config.vulquantafs.users,
      { username: "", password: "", readonly: false, admin: false },
    ];
    updateConfig("vulquantafs.users", newUsers);
  };

  const removeUser = (index: number) => {
    const newUsers = config.vulquantafs.users.filter((_, i) => i !== index);
    updateConfig("vulquantafs.users", newUsers);
  };

  const updateUser = <K extends keyof UserConfig>(
    index: number,
    field: K,
    value: UserConfig[K]
  ) => {
    const newUsers = [...config.vulquantafs.users];
    newUsers[index] = { ...newUsers[index], [field]: value };
    updateConfig("vulquantafs.users", newUsers);
  };

  return (
    <div className="dcfs-page">
      <Container
        maxWidth={mounted && settings.fullWidth ? false : "lg"}
        sx={{ py: { xs: 3, md: 6 } }}
      >
        <Typography
          variant="h3"
          component="h1"
          gutterBottom
          align="center"
          sx={{ fontSize: { xs: "1.8rem", sm: "3rem" } }}
          className="dcfs-gradient-text"
        >
          VulquantaFS Config Generator
        </Typography>

      <Typography
        variant="h6"
        color="text.secondary"
        align="center"
        sx={{ mb: 4 }}
      >
        Answer the questions below and get the settings file for your own server
      </Typography>

      <Alert severity="warning" sx={{ mb: 3 }}>
        <AlertTitle>Important</AlertTitle>
        The codes, tokens and passwords you fill in give access to your files.
        Never share them, and never put the config.yaml you download online.
      </Alert>

      <StartHere showAll={showAllHelp} onShowAllChange={setShowAllHelp} />

      {importResult && (
        <Alert
          severity={importResult.severity}
          onClose={() => setImportResult(null)}
          sx={{ mb: 3 }}
        >
          {importResult.message}
          {importResult.notes.length > 0 && (
            <Box component="ul" sx={{ m: 0, mt: 1, pl: 2.5 }}>
              {importResult.notes.map((note) => (
                <li key={note}>{note}</li>
              ))}
            </Box>
          )}
        </Alert>
      )}

      <ShowAllHelp.Provider value={showAllHelp}>
      <Box
        ref={columnsRef}
        sx={{
          display: "flex",
          gap: 2,
          alignItems: "stretch",
          flexDirection: { xs: "column", lg: "row" },
        }}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Paper className="dcfs-glass dcfs-fade-in" sx={{ p: { xs: 2, md: 4 } }}>
            <FormSection title="Stores" showDivider={false}>
              <SectionIntro>
                A store is one channel in Telegram or Discord where your files are
                kept. You need at least one. Add a second one if you want copies
                of your files in another place.
              </SectionIntro>
              {config.stores.map((store, index) => (
                <StoreField
                  key={index}
                  store={store}
                  telegramEnabled={config.telegram.enabled}
                  discordEnabled={config.discord.enabled}
                  onUpdate={(field, value) => updateStore(index, field, value)}
                  onDelete={
                    config.stores.length > 1
                      ? () => removeStore(index)
                      : undefined
                  }
                  nameErrors={getStoreNameErrors(index)}
                  channelErrors={getStoreChannelErrors(index)}
                />
              ))}
              <Button
                startIcon={<Add />}
                onClick={addStore}
                variant="outlined"
                size="small"
                sx={{ width: "fit-content" }}
              >
                Add Another Store
              </Button>
            </FormSection>

            <FormSection title="File Systems">
              <SectionIntro>
                A file system is a main folder you see when you connect. You need at
                least one. Here you choose in which store its files go, where the
                list of files is kept and whether there are extra copies.
              </SectionIntro>
              {config.filesystems.map((filesystem, index) => (
                <FilesystemField
                  key={index}
                  filesystem={filesystem}
                  stores={config.stores}
                  onUpdate={(field, value) =>
                    updateFilesystem(index, field, value)
                  }
                  onUpdateMetadata={(entry) =>
                    updateFilesystemMetadata(index, entry)
                  }
                  onUpdateMetadataMirror={(mirrorIndex, entry) =>
                    updateFilesystemMetadataMirror(index, mirrorIndex, entry)
                  }
                  onAddMetadataMirror={() => addFilesystemMetadataMirror(index)}
                  onRemoveMetadataMirror={(mirrorIndex) =>
                    removeFilesystemMetadataMirror(index, mirrorIndex)
                  }
                  onDelete={
                    config.filesystems.length > 1
                      ? () => removeFilesystem(index)
                      : undefined
                  }
                  nameErrors={getFilesystemNameErrors(index)}
                  primaryErrors={getFilesystemPrimaryErrors(index)}
                  mirrorErrors={getFilesystemMirrorErrors(index)}
                  metadataErrors={getFilesystemMetadataErrors(index)}
                  needsSharedStore={filesystemNeedsSharedStore(index)}
                  cacheEnabled={config.vulquantafs.cache.enabled}
                />
              ))}
              <Button
                startIcon={<Add />}
                onClick={addFilesystem}
                variant="outlined"
                size="small"
                sx={{ width: "fit-content" }}
              >
                Add Another File System
              </Button>
            </FormSection>

            <FormSection title="Telegram (Optional)">
              <SectionIntro>
                The codes your server needs to get into your Telegram channel. Skip
                this if you only use Discord.
              </SectionIntro>
              <Explained id="telegramEnabled">
                <FormControlLabel
                  label="Enable the Telegram backend"
                  control={
                    <Checkbox
                      checked={config.telegram.enabled}
                      onChange={(e) =>
                        updateConfig("telegram.enabled", e.target.checked)
                      }
                    />
                  }
                />
              </Explained>
              {!config.telegram.enabled && (
                <Alert severity="info">
                  Telegram is off: no Telegram store can be used and the
                  block is left out of the config. A Discord-only deployment
                  needs the Discord backend below.
                </Alert>
              )}
              {config.telegram.enabled && !telegramUsed && (
                <Alert severity="info">
                  No store uses Telegram; this block is left out of the
                  config.
                </Alert>
              )}
              {config.telegram.enabled && (
                <>
                  <Box
                    sx={{
                      display: "flex",
                      flexWrap: "wrap",
                      alignItems: "center",
                      gap: 2,
                      mb: 2,
                    }}
                  >
                    <Typography variant="h6">API Credentials</Typography>
                    <Button
                      variant="outlined"
                      size="small"
                      component="a"
                      href="https://my.telegram.org/apps"
                      target="_blank"
                      rel="noopener noreferrer"
                      sx={{ textTransform: "none" }}
                    >
                      Get API Keys
                    </Button>
                  </Box>
                  <FieldRow justifyContent="space-between">
                    <Explained id="apiId">
                      <ConfigTextField
                        label="API ID"
                        value={config.telegram.api_id}
                        onChange={(e) =>
                          updateConfig("telegram.api_id", e.target.value)
                        }
                        style={{ flex: 1 }}
                        required={telegramUsed}
                      />
                    </Explained>
                    <Explained id="apiHash">
                      <ConfigTextField
                        label="API Hash"
                        value={config.telegram.api_hash}
                        onChange={(e) =>
                          updateConfig("telegram.api_hash", e.target.value)
                        }
                        style={{ flex: 1 }}
                        required={telegramUsed}
                      />
                    </Explained>
                    <Explained id="telegramLib">
                      <FormControl size="small" sx={{ minWidth: 200 }}>
                        <InputLabel>Telegram Library</InputLabel>
                        <Select
                          value={config.telegram.lib}
                          label="Telegram Library"
                          onChange={(e) =>
                            updateConfig(
                              "telegram.lib",
                              e.target.value as "pyrogram" | "telethon"
                            )
                          }
                        >
                          <MenuItem value="pyrogram">Pyrogram</MenuItem>
                          <MenuItem value="telethon">Telethon</MenuItem>
                        </Select>
                      </FormControl>
                    </Explained>
                  </FieldRow>

                  <Explained id="accountUpload">
                    <FormControlLabel
                      label="Upload files over 2 GB with my own Telegram Premium account"
                      control={
                        <Checkbox
                          checked={withUserAccountUpload}
                          onChange={(e) => {
                            setWithUserAccountUpload(e.target.checked);
                          }}
                        />
                      }
                    />
                  </Explained>
                  <Explained id="accountDownload">
                    <FormControlLabel
                      label="Download with my own Telegram account"
                      control={
                        <Checkbox
                          checked={withUserAccountDownload}
                          onChange={(e) => {
                            setWithUserAccountDownload(e.target.checked);
                          }}
                        />
                      }
                    />
                  </Explained>
                  {offerAccountPinned && (
                    <Explained id="accountPinned">
                      <FormControlLabel
                        label="Keep my own Telegram account from the loaded config"
                        control={
                          <Checkbox
                            checked={withUserAccountPinned}
                            onChange={(e) => {
                              setWithUserAccountPinned(e.target.checked);
                            }}
                          />
                        }
                      />
                    </Explained>
                  )}

                  <Box>
                    <Box
                      sx={{
                        display: "flex",
                        flexWrap: "wrap",
                        alignItems: "center",
                        gap: 2,
                        mt: 2,
                        mb: 2,
                      }}
                    >
                      <Typography variant="h6">Bot Tokens</Typography>
                      <Button
                        variant="outlined"
                        size="small"
                        component="a"
                        href="https://t.me/botfather"
                        target="_blank"
                        rel="noopener noreferrer"
                        sx={{ textTransform: "none" }}
                      >
                        @BotFather
                      </Button>
                    </Box>
                    <Explained id="telegramBots" />
                    {config.telegram.bot.tokens.map((token, index) => (
                      <BotTokenField
                        key={index}
                        index={index}
                        value={token}
                        onChange={(value) => updateBotToken(index, value)}
                        onDelete={
                          index > 0 ? () => removeBotToken(index) : undefined
                        }
                      />
                    ))}
                    <Button
                      startIcon={<Add />}
                      onClick={addBotToken}
                      variant="outlined"
                      size="small"
                      sx={{ mt: 1 }}
                    >
                      Add Another Bot Token
                    </Button>
                  </Box>
                </>
              )}
            </FormSection>

            <FormSection title="Discord (Optional)">
              <SectionIntro>
                The codes your server needs to get into your Discord channel. Skip
                this if you only use Telegram.
              </SectionIntro>
              <Explained id="discordEnabled">
                <FormControlLabel
                  label="Enable the Discord backend"
                  control={
                    <Checkbox
                      checked={config.discord.enabled}
                      onChange={(e) => updateDiscord("enabled", e.target.checked)}
                    />
                  }
                />
              </Explained>
              {config.discord.enabled && (
                <>
                  <Explained id="discordBots" />
                  {config.discord.bot_tokens.map((token, index) => (
                    <BotTokenField
                      key={index}
                      index={index}
                      value={token}
                      onChange={(value) => updateDiscordToken(index, value)}
                      onDelete={
                        index > 0
                          ? () =>
                              updateDiscord(
                                "bot_tokens",
                                config.discord.bot_tokens.filter(
                                  (_, i) => i !== index
                                )
                              )
                          : undefined
                      }
                    />
                  ))}
                  <Button
                    startIcon={<Add />}
                    onClick={() =>
                      updateDiscord("bot_tokens", [
                        ...config.discord.bot_tokens,
                        "",
                      ])
                    }
                    variant="outlined"
                    size="small"
                    sx={{ width: "fit-content" }}
                  >
                    Add Another Bot Token
                  </Button>
                  <FieldRow>
                    <Explained id="discordLimit">
                      <FormControl size="small" sx={{ minWidth: 260 }}>
                        <InputLabel>Attachment Limit</InputLabel>
                        <Select
                          value={config.discord.max_file_size_bytes}
                          label="Attachment Limit"
                          onChange={(e) =>
                            updateDiscord(
                              "max_file_size_bytes",
                              Number(e.target.value)
                            )
                          }
                        >
                          <MenuItem value={10000000}>
                            10 MB (safe everywhere)
                          </MenuItem>
                          <MenuItem value={20000000}>
                            20 MB (unboosted server, since Aug 2026)
                          </MenuItem>
                          <MenuItem value={50000000}>50 MB (boost level 2)</MenuItem>
                          <MenuItem value={100000000}>
                            100 MB (boost level 3)
                          </MenuItem>
                          {![1e7, 2e7, 5e7, 1e8].includes(
                            config.discord.max_file_size_bytes
                          ) && (
                            <MenuItem value={config.discord.max_file_size_bytes}>
                              {config.discord.max_file_size_bytes / 1e6} MB (from
                              your config)
                            </MenuItem>
                          )}
                        </Select>
                      </FormControl>
                    </Explained>
                  </FieldRow>
                  <Explained id="discordDelete">
                    <FormControlLabel
                      label="Delete Discord messages when a file is removed"
                      control={
                        <Checkbox
                          checked={config.discord.delete_messages_on_remove}
                          onChange={(e) =>
                            updateDiscord(
                              "delete_messages_on_remove",
                              e.target.checked
                            )
                          }
                        />
                      }
                    />
                  </Explained>
                </>
              )}
            </FormSection>

            <FormSection title="VulquantaFS">
              <SectionIntro>
                Who may log in, and how the server can be reached.
              </SectionIntro>
              <Box>
                <Typography variant="h6" sx={{ mb: 2 }}>
                  Users
                </Typography>
                <Explained id="users" />
                {config.vulquantafs.users.every((user) => user.username.trim() === "") && (
                  <Alert severity="error" sx={{ mb: 2 }}>
                    There is no username. Everybody who can reach the server
                    can now read all your files.
                  </Alert>
                )}
                {config.vulquantafs.users.map((user, index) => (
                  <UserField
                    key={index}
                    username={user.username}
                    password={user.password}
                    readonly={user.readonly}
                    admin={user.admin}
                    onUsernameChange={(username) =>
                      updateUser(index, "username", username)
                    }
                    onPasswordChange={(password) =>
                      updateUser(index, "password", password)
                    }
                    onReadonlyChange={(readonly) =>
                      updateUser(index, "readonly", readonly)
                    }
                    onAdminChange={(admin) => {
                      updateUser(index, "admin", admin);
                    }}
                    onDelete={index > 0 ? () => removeUser(index) : undefined}
                    canDelete={index > 0}
                  />
                ))}
                <Button
                  startIcon={<Add />}
                  onClick={addUser}
                  variant="outlined"
                  size="small"
                  sx={{ mt: 1, width: "fit-content" }}
                >
                  Add Another User
                </Button>
              </Box>
              <Typography variant="h6" sx={{ mt: 2, mb: 1 }}>
                Secret of the Server (JWT)
              </Typography>
              <Explained id="jwtSecret">
                <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1, mb: 2 }}>
                  <ConfigTextField
                    label="JWT Secret"
                    value={config.vulquantafs.jwt.secret}
                    onChange={(e) =>
                      updateConfig("vulquantafs.jwt.secret", e.target.value)
                    }
                    sx={{ flex: 1 }}
                  />
                  <Button
                    variant="outlined"
                    size="small"
                    startIcon={<Refresh />}
                    onClick={regenerateJwtSecret}
                    sx={{ minWidth: "120px" }}
                  >
                    Regenerate
                  </Button>
                </Box>
              </Explained>
              <Typography variant="h6" sx={{ mt: 2, mb: 1 }}>
                Address of the Server
              </Typography>
              <FieldRow>
                <Explained id="serverHost">
                  <ConfigTextField
                    label="Host"
                    value={config.vulquantafs.server.host}
                    onChange={(e) =>
                      updateConfig("vulquantafs.server.host", e.target.value)
                    }
                    width={200}
                  />
                </Explained>
                <Explained id="serverPort">
                  <ConfigTextField
                    label="Port"
                    type="number"
                    value={config.vulquantafs.server.port}
                    onChange={(e) =>
                      updateConfig("vulquantafs.server.port", parseInt(e.target.value))
                    }
                    width={120}
                  />
                </Explained>
              </FieldRow>
              <Typography variant="body2" color="text.secondary">
                On the computer that runs the server, connect to{" "}
                <code>
                  http://localhost:{config.vulquantafs.server.port}/webdav
                </code>
                . On another device, replace <code>localhost</code> by the
                address of that computer in your network, such as{" "}
                <code>192.168.1.10</code>.
              </Typography>
            </FormSection>

            <FormSection title="SFTP (Optional)">
              <SectionIntro>
                A second way to open the same files, next to WebDAV. Skip this if
                WebDAV is enough for you.
              </SectionIntro>
              <Explained id="sftpEnabled">
                <FormControlLabel
                  label="Enable the SFTP interface"
                  control={
                    <Checkbox
                      checked={config.vulquantafs.sftp.enabled}
                      onChange={(e) =>
                        updateConfig("vulquantafs.sftp", {
                          ...config.vulquantafs.sftp,
                          enabled: e.target.checked,
                        })
                      }
                    />
                  }
                />
              </Explained>
              {config.vulquantafs.sftp.enabled && (
                <>
                  <FieldRow>
                    <Explained id="sftpHost">
                      <ConfigTextField
                        label="Host"
                        value={config.vulquantafs.sftp.host}
                        onChange={(e) =>
                          updateConfig("vulquantafs.sftp", {
                            ...config.vulquantafs.sftp,
                            host: e.target.value,
                          })
                        }
                        width={200}
                      />
                    </Explained>
                    <Explained id="sftpPort">
                      <ConfigTextField
                        label="Port"
                        type="number"
                        value={config.vulquantafs.sftp.port}
                        onChange={(e) =>
                          updateConfig("vulquantafs.sftp", {
                            ...config.vulquantafs.sftp,
                            port: parseInt(e.target.value),
                          })
                        }
                        width={120}
                      />
                    </Explained>
                  </FieldRow>
                  <Typography variant="body2" color="text.secondary">
                    In your program, choose SFTP, with port{" "}
                    {config.vulquantafs.sftp.port} and the address of the
                    computer that runs the server. In a terminal:{" "}
                    <code>
                      sftp -P {config.vulquantafs.sftp.port}{" "}
                      {config.vulquantafs.users[0]?.username || "user"}@192.168.1.10
                    </code>
                  </Typography>
                  <FieldRow>
                    <Explained id="sftpHostKey">
                      <ConfigTextField
                        label="Host Key File"
                        value={config.vulquantafs.sftp.host_key_file}
                        onChange={(e) =>
                          updateConfig("vulquantafs.sftp", {
                            ...config.vulquantafs.sftp,
                            host_key_file: e.target.value,
                          })
                        }
                        width={280}
                      />
                    </Explained>
                    <Explained id="sftpBuffer">
                      <ConfigTextField
                        label="Upload Buffer (MB)"
                        type="number"
                        value={config.vulquantafs.sftp.upload_buffer_size_mb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.sftp", {
                            ...config.vulquantafs.sftp,
                            upload_buffer_size_mb: parseInt(e.target.value),
                          })
                        }
                        width={180}
                      />
                    </Explained>
                  </FieldRow>
                  <Explained id="sftpKeysDir">
                    <ConfigTextField
                      label="Authorized Keys Directory (optional)"
                      value={config.vulquantafs.sftp.authorized_keys_dir}
                      onChange={(e) =>
                        updateConfig("vulquantafs.sftp", {
                          ...config.vulquantafs.sftp,
                          authorized_keys_dir: e.target.value,
                        })
                      }
                      width={360}
                    />
                  </Explained>
                  <SftpSecurityField
                    sftp={config.vulquantafs.sftp}
                    onChange={(sftp) => updateConfig("vulquantafs.sftp", sftp)}
                  />
                </>
              )}
            </FormSection>

            <FormSection title="Encryption (Optional)">
              <SectionIntro>
                Makes your files unreadable for Telegram, Discord and everybody else
                who gets into the channel. Decide this before you upload your
                first file.
              </SectionIntro>
              <EncryptionField
                config={config.vulquantafs.encryption}
                onUpdate={(field, value) =>
                  updateConfig("vulquantafs.encryption", {
                    ...config.vulquantafs.encryption,
                    [field]: value,
                  })
                }
              />
            </FormSection>

            <FormSection title="Local Cache (Optional)">
              <SectionIntro>
                Uses the disk of your server to open files faster and to make copies
                with less internet traffic.
              </SectionIntro>
              <Explained id="cacheEnabled">
                <FormControlLabel
                  label="Enable the local cache"
                  control={
                    <Checkbox
                      checked={config.vulquantafs.cache.enabled}
                      onChange={(e) =>
                        updateConfig("vulquantafs.cache", {
                          ...config.vulquantafs.cache,
                          enabled: e.target.checked,
                        })
                      }
                    />
                  }
                />
              </Explained>
              {config.vulquantafs.cache.enabled && (
                <>
                  <FieldRow>
                    <Explained id="cacheDir">
                      <ConfigTextField
                        label="Directory (relative to the data dir)"
                        value={config.vulquantafs.cache.dir}
                        onChange={(e) =>
                          updateConfig("vulquantafs.cache", {
                            ...config.vulquantafs.cache,
                            dir: e.target.value,
                          })
                        }
                        width={260}
                      />
                    </Explained>
                    <Explained id="cacheBlock">
                      <ConfigTextField
                        label="Block size (KiB)"
                        type="number"
                        value={config.vulquantafs.cache.block_kb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.cache", {
                            ...config.vulquantafs.cache,
                            block_kb: parseInt(e.target.value) || 0,
                          })
                        }
                        error={config.vulquantafs.cache.block_kb < 64}
                        helperText={
                          config.vulquantafs.cache.block_kb < 64 ? "At least 64 KiB" : undefined
                        }
                        width={160}
                      />
                    </Explained>
                  </FieldRow>
                  <FieldRow>
                    <Explained id="cacheSize">
                      <ConfigTextField
                        label="Total budget (MB, 0 = unlimited)"
                        type="number"
                        value={config.vulquantafs.cache.max_size_mb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.cache", {
                            ...config.vulquantafs.cache,
                            max_size_mb: parseInt(e.target.value) || 0,
                          })
                        }
                        width={220}
                      />
                    </Explained>
                    <Explained id="cacheFiles">
                      <ConfigTextField
                        label="Max cached versions (0 = unlimited)"
                        type="number"
                        value={config.vulquantafs.cache.max_files}
                        onChange={(e) =>
                          updateConfig("vulquantafs.cache", {
                            ...config.vulquantafs.cache,
                            max_files: parseInt(e.target.value) || 0,
                          })
                        }
                        width={240}
                      />
                    </Explained>
                    <Explained id="cacheFileSize">
                      <ConfigTextField
                        label="Max staged version (MB, 0 = unlimited)"
                        type="number"
                        value={config.vulquantafs.cache.max_file_size_mb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.cache", {
                            ...config.vulquantafs.cache,
                            max_file_size_mb: parseInt(e.target.value) || 0,
                          })
                        }
                        width={260}
                      />
                    </Explained>
                  </FieldRow>
                  <FieldRow>
                    <Explained id="cacheMinFree">
                      <ConfigTextField
                        label="Keep free on disk (MB, 0 = off)"
                        type="number"
                        value={config.vulquantafs.cache.min_free_mb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.cache", {
                            ...config.vulquantafs.cache,
                            min_free_mb: parseInt(e.target.value) || 0,
                          })
                        }
                        
                        width={220}
                      />
                    </Explained>
                    <Explained id="cacheAge">
                      <ConfigTextField
                        label="Drop entries unread for (hours, 0 = never)"
                        type="number"
                        value={config.vulquantafs.cache.max_age_hours}
                        onChange={(e) =>
                          updateConfig("vulquantafs.cache", {
                            ...config.vulquantafs.cache,
                            max_age_hours: parseInt(e.target.value) || 0,
                          })
                        }
                        width={260}
                      />
                    </Explained>
                    <Explained id="cacheFill">
                      <ConfigTextField
                        label="Sweep down to (% of budget)"
                        type="number"
                        value={config.vulquantafs.cache.target_fill_percent}
                        onChange={(e) =>
                          updateConfig("vulquantafs.cache", {
                            ...config.vulquantafs.cache,
                            target_fill_percent: parseInt(e.target.value) || 0,
                          })
                        }
                        error={
                          config.vulquantafs.cache.target_fill_percent < 1 ||
                          config.vulquantafs.cache.target_fill_percent > 100
                        }
                        helperText={
                          config.vulquantafs.cache.target_fill_percent < 1 ||
                          config.vulquantafs.cache.target_fill_percent > 100
                            ? "Between 1 and 100"
                            : undefined
                        }
                        width={220}
                      />
                    </Explained>
                  </FieldRow>
                  <Explained id="cacheStage">
                    <FormControlLabel
                      label="Make the copies for the mirrors from the disk"
                      control={
                        <Checkbox
                          checked={config.vulquantafs.cache.stage_uploads}
                          onChange={(e) =>
                            updateConfig("vulquantafs.cache", {
                              ...config.vulquantafs.cache,
                              stage_uploads: e.target.checked,
                            })
                          }
                        />
                      }
                    />
                  </Explained>
                  <Explained id="cacheKeep">
                    <FormControlLabel
                      label="Keep files on the disk to open them faster"
                      control={
                        <Checkbox
                          checked={config.vulquantafs.cache.keep_for_reads}
                          onChange={(e) =>
                            updateConfig("vulquantafs.cache", {
                              ...config.vulquantafs.cache,
                              keep_for_reads: e.target.checked,
                            })
                          }
                        />
                      }
                    />
                  </Explained>
                </>
              )}
            </FormSection>

            <FormSection title="Large Folders (Optional)">
              <SectionIntro>
                Only interesting if you have folders with hundreds or thousands of
                files. Otherwise skip this.
              </SectionIntro>
              <Explained id="statInMetadata">
                <FormControlLabel
                  label="Keep sizes and dates in the list of files"
                  control={
                    <Checkbox
                      checked={config.vulquantafs.listing.stat_in_metadata}
                      onChange={(e) =>
                        updateConfig("vulquantafs.listing", {
                          ...config.vulquantafs.listing,
                          stat_in_metadata: e.target.checked,
                        })
                      }
                    />
                  }
                />
              </Explained>
              <Explained id="validateOnList">
                <FormControlLabel
                  label="Check whether files still exist when opening a folder"
                  control={
                    <Checkbox
                      checked={config.vulquantafs.listing.validate_on_list}
                      onChange={(e) =>
                        updateConfig("vulquantafs.listing", {
                          ...config.vulquantafs.listing,
                          validate_on_list: e.target.checked,
                        })
                      }
                    />
                  }
                />
              </Explained>
              <FieldRow>
                <Explained id="messageCache">
                  <ConfigTextField
                    label="Messages kept in memory per channel"
                    type="number"
                    value={config.vulquantafs.listing.message_cache_size}
                    onChange={(e) =>
                      updateConfig("vulquantafs.listing", {
                        ...config.vulquantafs.listing,
                        message_cache_size: parseInt(e.target.value) || 0,
                      })
                    }
                    error={config.vulquantafs.listing.message_cache_size < 1}
                    helperText={
                      config.vulquantafs.listing.message_cache_size < 1
                        ? "At least 1"
                        : undefined
                    }
                    width={260}
                  />
                </Explained>
              </FieldRow>
            </FormSection>

            <FormSection title="Proxies (Optional)">
              <SectionIntro>
                Only needed if your server cannot, or should not, connect to one of
                these services directly. Most people skip this.
              </SectionIntro>
              {(
                [
                  ["telegram", "Telegram"],
                  ["discord", "Discord"],
                  ["github", "GitHub"],
                  ["gitlab", "GitLab"],
                ] as [ProxyService, string][]
              ).map(([service, label]) => (
                <NetworkField
                  key={service}
                  service={service}
                  label={label}
                  value={config.network[service]}
                  onChange={(entry) =>
                    updateConfig("network", {
                      ...config.network,
                      [service]: entry,
                    })
                  }
                />
              ))}
            </FormSection>

            <FormSection title="Internet Speed (Optional)">
              <SectionIntro>
                Keeps part of your internet connection free for everybody else
                in the house, and measures how fast the connection is.
              </SectionIntro>
              <BandwidthField
                bandwidth={config.vulquantafs.bandwidth}
                onChange={(bandwidth) =>
                  updateConfig("vulquantafs.bandwidth", bandwidth)
                }
              />
            </FormSection>

            <FormSection title="Memory Limit (Optional)">
              <SectionIntro>
                A gentle brake for a computer with little memory. Most people skip
                this.
              </SectionIntro>
              <Explained id="memoryEnabled">
                <FormControlLabel
                  label="Limit memory use"
                  control={
                    <Checkbox
                      checked={config.vulquantafs.memory.enabled}
                      onChange={(e) =>
                        updateConfig("vulquantafs.memory", {
                          ...config.vulquantafs.memory,
                          enabled: e.target.checked,
                        })
                      }
                    />
                  }
                />
              </Explained>
              {config.vulquantafs.memory.enabled && (
                <FieldRow>
                  <Explained id="memoryMax">
                    <ConfigTextField
                      label="Budget (MB)"
                      type="number"
                      value={config.vulquantafs.memory.max_mb}
                      onChange={(e) =>
                        updateConfig("vulquantafs.memory", {
                          ...config.vulquantafs.memory,
                          max_mb: Number(e.target.value),
                        })
                      }
                      error={!memoryBudgetValid}
                      helperText={
                        !memoryBudgetValid
                          ? "A whole number, at least 64"
                          : undefined
                      }
                      width={200}
                    />
                  </Explained>
                </FieldRow>
              )}
            </FormSection>

            <FormSection title="Transfer Performance (Optional)">
              <SectionIntro>
                The fine-tuning of uploads to and downloads from Telegram. For
                people who like to experiment; everybody else can skip this.
              </SectionIntro>
              <Explained id="transferEnabled">
                <FormControlLabel
                  label="Tune transfer settings"
                  control={
                    <Checkbox
                      checked={config.vulquantafs.transfer.enabled}
                      onChange={(e) =>
                        updateConfig("vulquantafs.transfer", {
                          ...config.vulquantafs.transfer,
                          enabled: e.target.checked,
                        })
                      }
                    />
                  }
                />
              </Explained>
              {config.vulquantafs.transfer.enabled && (
                <>
                  <Typography variant="subtitle2" sx={{ mt: 1 }}>
                    Downloads
                  </Typography>
                  <FieldRow>
                    <Explained id="pieceSize">
                      <ConfigTextField
                        label="Piece Size (KB)"
                        type="number"
                        value={config.vulquantafs.transfer.download_piece_size_kb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            download_piece_size_kb: parseInt(e.target.value),
                          })
                        }
                        width={170}
                      />
                    </Explained>
                    <Explained id="piecesInFlight">
                      <ConfigTextField
                        label="Pieces In Flight"
                        type="number"
                        value={config.vulquantafs.transfer.download_pieces_in_flight}
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            download_pieces_in_flight: parseInt(e.target.value),
                          })
                        }
                        width={170}
                      />
                    </Explained>
                    <Explained id="splitAbove">
                      <ConfigTextField
                        label="Split Above (MB)"
                        type="number"
                        value={
                          config.vulquantafs.transfer.parallel_download_threshold_mb
                        }
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            parallel_download_threshold_mb: parseInt(
                              e.target.value
                            ),
                          })
                        }
                        width={170}
                      />
                    </Explained>
                  </FieldRow>
                  <Typography
                    variant="body2"
                    color="text.secondary"
                    sx={{ mb: 1 }}
                  >
                    With these values, one download takes up to{" "}
                    <strong>
                      {(
                        (config.vulquantafs.transfer.download_piece_size_kb *
                          config.vulquantafs.transfer.download_pieces_in_flight) /
                        1024
                      ).toFixed(0)}{" "}
                      MB of memory
                    </strong>
                    . Two downloads at the same time take twice as much.
                  </Typography>

                  <Typography variant="subtitle2" sx={{ mt: 1 }}>
                    Connections
                  </Typography>
                  <Explained id="connectionPool">
                    <ConfigTextField
                      label="Connections Per Bot"
                      type="number"
                      value={config.vulquantafs.transfer.connection_pool_size}
                      onChange={(e) =>
                        updateConfig("vulquantafs.transfer", {
                          ...config.vulquantafs.transfer,
                          connection_pool_size: parseInt(e.target.value),
                        })
                      }
                      width={200}
                    />
                  </Explained>

                  <Typography variant="subtitle2" sx={{ mt: 1 }}>
                    Uploads
                  </Typography>
                  <FieldRow>
                    <Explained id="workersSmall">
                      <ConfigTextField
                        label="Workers (Small Files)"
                        type="number"
                        value={config.vulquantafs.transfer.upload_workers_small}
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            upload_workers_small: parseInt(e.target.value),
                          })
                        }
                        width={190}
                      />
                    </Explained>
                    <Explained id="workersBig">
                      <ConfigTextField
                        label="Workers (Large Files)"
                        type="number"
                        value={config.vulquantafs.transfer.upload_workers_big}
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            upload_workers_big: parseInt(e.target.value),
                          })
                        }
                        width={190}
                      />
                    </Explained>
                    <Explained id="partSize">
                      <FormControl size="small" sx={{ minWidth: 150 }}>
                        <InputLabel>Part Size (KB)</InputLabel>
                        <Select
                          label="Part Size (KB)"
                          value={config.vulquantafs.transfer.upload_part_size_kb}
                          onChange={(e) =>
                            updateConfig("vulquantafs.transfer", {
                              ...config.vulquantafs.transfer,
                              upload_part_size_kb: Number(e.target.value),
                            })
                          }
                        >
                          {[64, 128, 256, 512].map((size) => (
                            <MenuItem key={size} value={size}>
                              {size}
                            </MenuItem>
                          ))}
                        </Select>
                      </FormControl>
                    </Explained>
                    <Explained id="teeBuffer">
                      <ConfigTextField
                        label="Tee Buffer per Mirror (MB)"
                        type="number"
                        value={config.vulquantafs.transfer.tee_buffer_mb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            tee_buffer_mb: parseInt(e.target.value) || 1,
                          })
                        }
                        width={220}
                      />
                    </Explained>
                  </FieldRow>

                  <Typography variant="subtitle2" sx={{ mt: 1 }}>
                    Chunk Cache
                  </Typography>
                  <FieldRow>
                    <Explained id="chunkCacheSize">
                      <ConfigTextField
                        label="Cache Budget (MB)"
                        type="number"
                        value={config.vulquantafs.transfer.chunk_cache_mb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            chunk_cache_mb: parseInt(e.target.value),
                          })
                        }
                        width={170}
                      />
                    </Explained>
                    <Explained id="chunkCacheBlock">
                      <ConfigTextField
                        label="Block Size (KB)"
                        type="number"
                        value={config.vulquantafs.transfer.chunk_cache_block_kb}
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            chunk_cache_block_kb: parseInt(e.target.value),
                          })
                        }
                        width={170}
                      />
                    </Explained>
                    <Explained id="chunkCacheReadahead">
                      <ConfigTextField
                        label="Read-Ahead Blocks"
                        type="number"
                        value={config.vulquantafs.transfer.chunk_cache_readahead}
                        onChange={(e) =>
                          updateConfig("vulquantafs.transfer", {
                            ...config.vulquantafs.transfer,
                            chunk_cache_readahead: parseInt(e.target.value),
                          })
                        }
                        width={170}
                      />
                    </Explained>
                  </FieldRow>
                </>
              )}
            </FormSection>
          </Paper>
        </Box>

        <ColumnResizeHandle
          containerRef={columnsRef}
          width={sidebarWidth}
          onChange={setDragWidth}
          onCommit={(width) => {
            setDragWidth(null);
            setSidebarWidth(width);
          }}
          onReset={() => {
            setDragWidth(null);
            setSidebarWidth(DEFAULT_SETTINGS.sidebarWidth);
          }}
        />

        <Box
          sx={{
            width: { xs: "100%", lg: sidebarWidth },
            maxWidth: { lg: "calc(100% - 522px)" },
            flexShrink: 0,
          }}
        >
          <Paper
            className="dcfs-glass"
            sx={{
              p: 3,
              position: { xs: "static", lg: "sticky" },
              top: 24,
              // Taller than the viewport, the panel scrolls on its own so
              // the Docker command below the YAML stays reachable.
              maxHeight: { lg: "calc(100vh - 48px)" },
              overflowY: "auto",
            }}
          >
            <Typography variant="h6" gutterBottom>
              Generated Configuration
            </Typography>
            <Explained id="yamlButtons" />

            <Box sx={{ mb: 2 }}>
              {exportInvalid && (
                <Alert severity="error" sx={{ mb: 1 }}>
                  {incompleteProxies.length > 0 && (
                    <>
                      Finish or turn off the proxy for{" "}
                      {incompleteProxies.join(", ")} (a host and a valid port
                      are required; a password needs a username, and socks4
                      has no password) before exporting; otherwise that
                      service would connect directly.{" "}
                    </>
                  )}
                  {!memoryBudgetValid && (
                    <>
                      The memory budget must be a whole number of at least 64
                      MB, or turn the limit off.{" "}
                    </>
                  )}
                  {missingNumbers.length > 0 && (
                    <>Fill in a number for {missingNumbers.join(", ")}. </>
                  )}
                  {portError && <>{portError} </>}
                  {doubleUser !== undefined && (
                    <>There are two users called {doubleUser}. </>
                  )}
                  {sftpError && <>SFTP: {sftpError} </>}
                  {internetError && <>Internet speed: {internetError} </>}
                  {renewalErrors.length > 0 && (
                    <>GitLab token renewal: {renewalErrors.join(". ")} </>
                  )}
                  {passwords.failed && (
                    <>
                      This browser could not make the password hashes. Make
                      them with <code>python -m vulquantafs.passwords</code>{" "}
                      and paste them in as the password.
                    </>
                  )}
                </Alert>
              )}
              <Button
                fullWidth
                disabled={exportBlocked}
                variant="contained"
                startIcon={<Download />}
                onClick={downloadConfig}
                sx={{ mb: 1 }}
              >
                Download config.yaml
              </Button>
              <Button
                fullWidth
                variant="outlined"
                disabled={exportBlocked}
                startIcon={<ContentCopy />}
                onClick={copyToClipboard}
                sx={{ mb: 1 }}
              >
                Copy to Clipboard
              </Button>
              <Button
                fullWidth
                variant="outlined"
                disabled={exportBlocked}
                startIcon={<BugReport />}
                onClick={downloadRedactedConfig}
                sx={{ mb: 1 }}
              >
                Download redacted config
              </Button>
              <LoadFileButton
                label="Load Existing config.yaml"
                fullWidth
                onLoad={loadConfig}
                onError={(message) =>
                  setImportResult({
                    severity: "error",
                    message: `The file could not be read: ${message}`,
                    notes: [],
                  })
                }
              />
            </Box>

            <Card
              variant="outlined"
              sx={{
                borderColor: "rgba(148, 163, 184, 0.2)",
                backgroundColor: "rgba(10, 16, 30, 0.8)",
                borderRadius: 2,
                overflow: "hidden",
              }}
            >
              <CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 0.5,
                    px: 1.5,
                    py: 1,
                    borderBottom: "1px solid rgba(148, 163, 184, 0.15)",
                  }}
                >
                  {["#ff5f57", "#febc2e", "#28c840"].map((color) => (
                    <Box
                      key={color}
                      sx={{
                        width: 10,
                        height: 10,
                        borderRadius: "50%",
                        backgroundColor: color,
                      }}
                    />
                  ))}
                  <Typography
                    variant="caption"
                    sx={{
                      ml: 1,
                      color: "#64748b",
                      fontFamily: "var(--font-geist-mono), monospace",
                    }}
                  >
                    config.yaml
                  </Typography>
                </Box>
                <SyntaxHighlighter
                  language="yaml"
                  style={vscDarkPlus}
                  wrapLongLines
                  customStyle={{
                    fontSize: "0.75rem",
                    margin: 0,
                    background: "transparent",
                  }}
                  codeTagProps={{
                    style: {
                      ...vscDarkPlus["code[class*=\"language-\"]"],
                      whiteSpace: "pre-wrap",
                      wordBreak: "break-word",
                    },
                  }}
                >
                  {generateYaml()}
                </SyntaxHighlighter>
              </CardContent>
            </Card>

            <Divider sx={{ my: 3 }} />

            <DockerRunPanel
              image={DOCKERHUB_IMAGE}
              ghcrImage={GHCR_IMAGE}
              containerName="vulquantafs"
              dataDir="/home/vulquantafs/.vulquantafs"
              hostDirName=".vulquantafs"
              needsLogin={needsAccountLogin}
              hostGateway={(Object.keys(config.network) as ProxyService[]).some(
                (s) =>
                  config.network[s].enabled &&
                  config.network[s].location === "docker_host"
              )}
              ports={[
                config.vulquantafs.server.port,
                ...(config.vulquantafs.sftp.enabled ? [config.vulquantafs.sftp.port] : []),
              ]}
              envVars={
                config.vulquantafs.encryption.enabled &&
                config.vulquantafs.encryption.passphrase_source === "passphrase_env" &&
                config.vulquantafs.encryption.passphrase_env.trim() !== ""
                  ? [config.vulquantafs.encryption.passphrase_env.trim()]
                  : []
              }
            />
          </Paper>
        </Box>
      </Box>
      </ShowAllHelp.Provider>
      </Container>
      <CustomizePanel />
    </div>
  );
}
