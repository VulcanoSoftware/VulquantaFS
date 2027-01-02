import { Add, Delete } from "@mui/icons-material";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  OutlinedInput,
  Select,
  Switch,
  Typography,
} from "@mui/material";
import {
  FilesystemConfig,
  MetadataEntry,
  MetadataLayout,
  MetadataPushMode,
  MetadataType,
  MirrorMode,
  StoreConfig,
  SyncMode,
  TokenRotationConfig,
  WriteAck,
  needsReupload,
  tokenRotationError,
} from "../types";
import { ConfigTextField } from "./ConfigTextField";
import { Explained } from "./Explained";

interface FilesystemFieldProps {
  filesystem: FilesystemConfig;
  stores: StoreConfig[];
  onUpdate: <K extends keyof FilesystemConfig>(
    field: K,
    value: FilesystemConfig[K]
  ) => void;
  onUpdateMetadata: (entry: MetadataEntry) => void;
  onUpdateMetadataMirror: (index: number, entry: MetadataEntry) => void;
  onAddMetadataMirror: () => void;
  onRemoveMetadataMirror: (index: number) => void;
  onDelete?: () => void;
  nameErrors?: string[];
  primaryErrors?: string[];
  mirrorErrors?: string[];
  metadataErrors?: string[];
  // Set when a mirror is the primary of another file system.
  needsSharedStore?: boolean;
  // Whether the local cache is on; write-back (write_ack: cache) needs it.
  cacheEnabled?: boolean;
}

const storeLabel = (store: StoreConfig) =>
  `${store.name || "(unnamed)"} · ${store.backend}`;

const layoutLabel = (layout: MetadataLayout): string =>
  layout === "document" ? "Single JSON document" : "Mirrored tree (default)";

interface MetadataStoreEditorProps {
  entry: MetadataEntry;
  // The stores this file system may pin its metadata in: its primary and
  // its mirrors. The loader refuses any other store.
  fsStores: StoreConfig[];
  stores: StoreConfig[];
  onChange: (entry: MetadataEntry) => void;
}

function MetadataStoreEditor({
  entry,
  fsStores,
  stores,
  onChange,
}: MetadataStoreEditorProps) {
  const update = (patch: Partial<MetadataEntry>) =>
    onChange({ ...entry, ...patch });
  const updateGithub = (
    field: keyof MetadataEntry["github_repo"],
    value: string | number
  ) => update({ github_repo: { ...entry.github_repo, [field]: value } });
  const updateGitlab = (
    field: keyof MetadataEntry["gitlab_repo"],
    value: string | number
  ) => update({ gitlab_repo: { ...entry.gitlab_repo, [field]: value } });
  const rotation = entry.gitlab_repo.token_rotation;
  const updateRotation = (patch: Partial<TokenRotationConfig>) =>
    update({
      gitlab_repo: {
        ...entry.gitlab_repo,
        token_rotation: { ...rotation, ...patch },
      },
    });

  return (
    <Box sx={{ mb: 1 }}>
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 1,
          mb: 1,
          flexWrap: "wrap",
        }}
      >
        <Explained id="metadataType">
          <FormControl size="small" sx={{ minWidth: 200 }}>
            <InputLabel>Metadata Type</InputLabel>
            <Select
              value={entry.type}
              label="Metadata Type"
              onChange={(e) =>
                update({ type: e.target.value as MetadataType })
              }
            >
              <MenuItem value="pinned_message">Pinned Message</MenuItem>
              <MenuItem value="github_repo">GitHub Repository</MenuItem>
              <MenuItem value="gitlab_repo">GitLab Repository</MenuItem>
            </Select>
          </FormControl>
        </Explained>
        {entry.type === "pinned_message" && (
          <Explained id="metadataStore">
            <FormControl size="small" sx={{ minWidth: 240 }}>
              <InputLabel shrink>Store</InputLabel>
              <Select
                value={
                  stores.some((s) => s.name === entry.store) ? entry.store : ""
                }
                label="Store"
                displayEmpty
                notched
                onChange={(e) => update({ store: e.target.value })}
              >
                <MenuItem value="">Primary store (default)</MenuItem>
                {fsStores.map((store) => (
                  <MenuItem key={store.name} value={store.name}>
                    {storeLabel(store)}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
          </Explained>
        )}
      </Box>
      {entry.type === "github_repo" && (
        <>
          <Box
            sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}
          >
            <Explained id="githubRepo">
              <ConfigTextField
                label="Repository"
                value={entry.github_repo.repo}
                onChange={(e) => updateGithub("repo", e.target.value)}
                required
                style={{ flex: 1 }}
              />
            </Explained>
            <Explained id="githubBranch">
              <ConfigTextField
                label="Commit/Branch"
                value={entry.github_repo.commit}
                onChange={(e) => updateGithub("commit", e.target.value)}
                width={200}
              />
            </Explained>
          </Box>
          <Explained id="githubToken">
            <Box
              sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}
            >
              <ConfigTextField
                label="Access Token"
                value={entry.github_repo.access_token}
                onChange={(e) => updateGithub("access_token", e.target.value)}
                type="password"
                required
                style={{ flex: 1 }}
              />
              <Button
                variant="outlined"
                component="a"
                size="large"
                href="https://github.com/settings/personal-access-tokens/new"
                target="_blank"
                rel="noopener noreferrer"
                sx={{ textTransform: "none" }}
              >
                Get Token
              </Button>
            </Box>
          </Explained>
          <Box
            sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}
          >
            <Explained id="metadataLayout">
              <FormControl size="small" sx={{ minWidth: 240 }}>
                <InputLabel>Layout</InputLabel>
                <Select
                  value={entry.github_repo.layout}
                  label="Layout"
                  onChange={(e) =>
                    updateGithub(
                      "layout",
                      e.target.value as MetadataLayout
                    )
                  }
                >
                  <MenuItem value="tree">{layoutLabel("tree")}</MenuItem>
                  <MenuItem value="document">{layoutLabel("document")}</MenuItem>
                </Select>
              </FormControl>
            </Explained>
            {entry.github_repo.layout === "document" && (
              <Explained id="metadataFilePath">
                <ConfigTextField
                  label="File Path"
                  value={entry.github_repo.file_path}
                  onChange={(e) => updateGithub("file_path", e.target.value)}
                  style={{ flex: 1 }}
                />
              </Explained>
            )}
            {entry.github_repo.layout === "tree" && (
              <Explained id="squashHistory">
                <ConfigTextField
                  label="Squash History At"
                  value={String(entry.github_repo.squash_history_max_commits)}
                  onChange={(e) =>
                    updateGithub(
                      "squash_history_max_commits",
                      Math.max(0, parseInt(e.target.value, 10) || 0)
                    )
                  }
                  width={220}
                />
              </Explained>
            )}
          </Box>
        </>
      )}
      {entry.type === "gitlab_repo" && (
        <>
          <Box
            sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}
          >
            <Explained id="gitlabRepo">
              <ConfigTextField
                label="Repository"
                value={entry.gitlab_repo.repo}
                onChange={(e) => updateGitlab("repo", e.target.value)}
                required
                style={{ flex: 1 }}
              />
            </Explained>
            <Explained id="gitlabBranch">
              <ConfigTextField
                label="Branch"
                value={entry.gitlab_repo.branch}
                onChange={(e) => updateGitlab("branch", e.target.value)}
                width={200}
              />
            </Explained>
          </Box>
          <Explained id="gitlabToken">
            <Box
              sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}
            >
              <ConfigTextField
                label="Access Token"
                value={entry.gitlab_repo.access_token}
                onChange={(e) => updateGitlab("access_token", e.target.value)}
                type="password"
                required
                style={{ flex: 1 }}
              />
              <Button
                variant="outlined"
                component="a"
                size="large"
                href="https://gitlab.com/-/user_settings/personal_access_tokens"
                target="_blank"
                rel="noopener noreferrer"
                sx={{ textTransform: "none" }}
              >
                Get Token
              </Button>
            </Box>
          </Explained>
          <Box sx={{ mb: 1 }}>
            <Explained id="tokenRotation">
              <FormControlLabel
                control={
                  <Switch
                    checked={rotation.enabled}
                    onChange={(e) => updateRotation({ enabled: e.target.checked })}
                  />
                }
                label="Renew the access token automatically before it expires"
              />
            </Explained>
            {rotation.enabled && (
              <Box
                sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1 }}
              >
                <Explained id="renewDaysBefore">
                  <ConfigTextField
                    label="Renew Days Before Expiry"
                    value={String(rotation.renew_days_before)}
                    onChange={(e) =>
                      updateRotation({
                        renew_days_before: Math.max(0, parseInt(e.target.value, 10) || 0),
                      })
                    }
                    error={tokenRotationError(rotation) !== null}
                    width={220}
                  />
                </Explained>
                <Explained id="tokenLifetime">
                  <ConfigTextField
                    label="New Token Valid For (Days)"
                    value={String(rotation.lifetime_days)}
                    onChange={(e) =>
                      updateRotation({
                        lifetime_days: Math.max(0, parseInt(e.target.value, 10) || 0),
                      })
                    }
                    error={tokenRotationError(rotation) !== null}
                    width={260}
                  />
                </Explained>
              </Box>
            )}
          </Box>
          <Box
            sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}
          >
            <Explained id="gitlabUrl">
              <ConfigTextField
                label="Base URL"
                value={entry.gitlab_repo.base_url}
                onChange={(e) => updateGitlab("base_url", e.target.value)}
                style={{ flex: 1 }}
              />
            </Explained>
            <Explained id="metadataLayout">
              <FormControl size="small" sx={{ minWidth: 220 }}>
                <InputLabel>Layout</InputLabel>
                <Select
                  value={entry.gitlab_repo.layout}
                  label="Layout"
                  onChange={(e) =>
                    updateGitlab(
                      "layout",
                      e.target.value as MetadataLayout
                    )
                  }
                >
                  <MenuItem value="tree">{layoutLabel("tree")}</MenuItem>
                  <MenuItem value="document">{layoutLabel("document")}</MenuItem>
                </Select>
              </FormControl>
            </Explained>
            {entry.gitlab_repo.layout === "document" && (
              <Explained id="metadataFilePath">
                <ConfigTextField
                  label="File Path"
                  value={entry.gitlab_repo.file_path}
                  onChange={(e) => updateGitlab("file_path", e.target.value)}
                  style={{ flex: 1 }}
                />
              </Explained>
            )}
            {entry.gitlab_repo.layout === "tree" && (
              <Explained id="blobFetch">
                <ConfigTextField
                  label="Blob Fetch Concurrency"
                  value={String(entry.gitlab_repo.blob_fetch_concurrency)}
                  onChange={(e) =>
                    updateGitlab(
                      "blob_fetch_concurrency",
                      Math.max(0, parseInt(e.target.value, 10) || 0)
                    )
                  }
                  width={220}
                />
              </Explained>
            )}
            {entry.gitlab_repo.layout === "tree" && (
              <Explained id="squashHistory">
                <ConfigTextField
                  label="Squash History At"
                  value={String(entry.gitlab_repo.squash_history_max_commits)}
                  onChange={(e) =>
                    updateGitlab(
                      "squash_history_max_commits",
                      Math.max(0, parseInt(e.target.value, 10) || 0)
                    )
                  }
                  width={220}
                />
              </Explained>
            )}
          </Box>
        </>
      )}
    </Box>
  );
}

export function FilesystemField({
  filesystem,
  stores,
  onUpdate,
  onUpdateMetadata,
  onUpdateMetadataMirror,
  onAddMetadataMirror,
  onRemoveMetadataMirror,
  onDelete,
  nameErrors = [],
  primaryErrors = [],
  mirrorErrors = [],
  metadataErrors = [],
  needsSharedStore = false,
  cacheEnabled = false,
}: FilesystemFieldProps) {
  const namedStores = stores.filter((s) => s.name.trim() !== "");
  const mirrorCandidates = namedStores.filter(
    (s) => s.name !== filesystem.primary
  );
  const reuploadMirror = needsReupload(filesystem, namedStores);

  return (
    <Box sx={{ mb: 3, pb: 2, borderBottom: 1, borderColor: "divider" }}>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 2 }}>
        <Explained id="fsName">
          <ConfigTextField
            label="File System Name"
            value={filesystem.name}
            onChange={(e) => onUpdate("name", e.target.value)}
            required
            error={nameErrors.length > 0}
            helperText={nameErrors.join("; ")}
            width={220}
          />
        </Explained>
        <Explained id="fsPrimary">
          <FormControl
            size="small"
            sx={{ minWidth: 220 }}
            error={primaryErrors.length > 0}
          >
            <InputLabel>Primary Store</InputLabel>
            <Select
              value={
                namedStores.some((s) => s.name === filesystem.primary)
                  ? filesystem.primary
                  : ""
              }
              label="Primary Store"
              onChange={(e) => onUpdate("primary", e.target.value)}
            >
              {namedStores.map((store) => (
                <MenuItem key={store.name} value={store.name}>
                  {storeLabel(store)}
                </MenuItem>
              ))}
            </Select>
            {primaryErrors.length > 0 && (
              <Typography variant="caption" color="error" sx={{ pl: 2 }}>
                {primaryErrors.join("; ")}
              </Typography>
            )}
          </FormControl>
        </Explained>
        {onDelete && (
          <Button
            color="error"
            size="small"
            startIcon={<Delete />}
            onClick={onDelete}
          >
            Remove this file system
          </Button>
        )}
      </Box>

      <Typography variant="subtitle2" sx={{ mb: 1 }}>
        Where the list of files is kept (metadata)
      </Typography>
      <MetadataStoreEditor
        entry={filesystem.metadata}
        fsStores={namedStores.filter((s) =>
          [filesystem.primary, ...filesystem.mirrors].includes(s.name)
        )}
        stores={namedStores}
        onChange={onUpdateMetadata}
      />

      <Typography variant="subtitle2" sx={{ mb: 1 }}>
        How changes to that list are saved
      </Typography>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}>
        <Explained id="pushMode">
          <FormControl size="small" sx={{ minWidth: 260 }}>
            <InputLabel>Write mode</InputLabel>
            <Select
              value={filesystem.metadata_push.mode}
              label="Write mode"
              onChange={(e) =>
                onUpdate("metadata_push", {
                  ...filesystem.metadata_push,
                  mode: e.target.value as MetadataPushMode,
                })
              }
            >
              <MenuItem value="coalesced">Coalesced (default)</MenuItem>
              <MenuItem value="inline">Inline</MenuItem>
            </Select>
          </FormControl>
        </Explained>
        {filesystem.metadata_push.mode === "coalesced" && (
          <Explained id="pushWindow">
            <ConfigTextField
              label="Window (ms)"
              value={String(filesystem.metadata_push.window_ms)}
              onChange={(e) =>
                onUpdate("metadata_push", {
                  ...filesystem.metadata_push,
                  window_ms: Math.max(0, parseInt(e.target.value, 10) || 0),
                })
              }
              width={220}
            />
          </Explained>
        )}
      </Box>
      <Explained id="pushParallel">
        <FormControlLabel
          label="Save all copies of the list at the same time"
          control={
            <Checkbox
              checked={filesystem.metadata_push.parallel_stores}
              onChange={(e) =>
                onUpdate("metadata_push", {
                  ...filesystem.metadata_push,
                  parallel_stores: e.target.checked,
                })
              }
            />
          }
        />
      </Explained>

      <Typography variant="subtitle2" sx={{ mb: 1 }}>
        Extra copies of that list
      </Typography>
      <Explained id="metadataMirrors" />
      {filesystem.metadata_mirrors.map((entry, index) => (
        <Box
          key={index}
          sx={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "flex-start",
            gap: 1,
            mb: 1,
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            p: 1,
          }}
        >
          <Box sx={{ flex: 1 }}>
            <MetadataStoreEditor
              entry={entry}
              fsStores={namedStores.filter((s) =>
                [filesystem.primary, ...filesystem.mirrors].includes(s.name)
              )}
              stores={namedStores}
              onChange={(updated) => onUpdateMetadataMirror(index, updated)}
            />
          </Box>
          <Button
            color="error"
            size="small"
            startIcon={<Delete />}
            onClick={() => onRemoveMetadataMirror(index)}
          >
            Remove this copy
          </Button>
        </Box>
      ))}
      <Button
        startIcon={<Add />}
        onClick={onAddMetadataMirror}
        variant="outlined"
        size="small"
        sx={{ width: "fit-content", mb: 1 }}
      >
        Add a Copy of the List
      </Button>
      {metadataErrors.length > 0 && (
        <Typography variant="body2" color="error" sx={{ mb: 2, pl: 2 }}>
          {metadataErrors.map((error, index) => (
            <Box key={index}>{error}</Box>
          ))}
        </Typography>
      )}

      <Typography variant="subtitle2" sx={{ mb: 1 }}>
        Extra copies of your files (mirrors)
      </Typography>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}>
        <Explained id="mirrors">
          <FormControl
            size="small"
            sx={{ flex: 1, minWidth: { xs: 0, sm: 300 } }}
            error={mirrorErrors.length > 0}
          >
            <InputLabel>Mirror Stores</InputLabel>
            <Select
              multiple
              value={filesystem.mirrors.filter((name) =>
                mirrorCandidates.some((s) => s.name === name)
              )}
              label="Mirror Stores"
              input={<OutlinedInput label="Mirror Stores" />}
              onChange={(e) =>
                onUpdate(
                  "mirrors",
                  (typeof e.target.value === "string"
                    ? e.target.value.split(",")
                    : e.target.value) as string[]
                )
              }
              renderValue={(selected) => (
                <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
                  {(selected as string[]).map((value) => (
                    <Chip key={value} label={value} size="small" />
                  ))}
                </Box>
              )}
            >
              {mirrorCandidates.map((store) => (
                <MenuItem key={store.name} value={store.name}>
                  {storeLabel(store)}
                </MenuItem>
              ))}
            </Select>
            {mirrorErrors.length > 0 && (
              <Typography variant="caption" color="error" sx={{ pl: 2 }}>
                {mirrorErrors.join("; ")}
              </Typography>
            )}
          </FormControl>
        </Explained>
      </Box>

      {filesystem.mirrors.length > 0 && (
        <>
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1, mb: 1 }}>
            <Explained id="copyMode">
              <FormControl size="small" sx={{ minWidth: 200 }}>
                <InputLabel>Copy Mode</InputLabel>
                <Select
                  value={filesystem.mode}
                  label="Copy Mode"
                  onChange={(e) =>
                    onUpdate("mode", e.target.value as MirrorMode)
                  }
                >
                  <MenuItem value="auto">Auto (recommended)</MenuItem>
                  <MenuItem value="forward">Forward only</MenuItem>
                  <MenuItem value="reupload">Re-upload only</MenuItem>
                </Select>
              </FormControl>
            </Explained>
            <Explained id="sync">
              <FormControl size="small" sx={{ minWidth: 200 }}>
                <InputLabel>Sync</InputLabel>
                <Select
                  value={filesystem.sync}
                  label="Sync"
                  onChange={(e) => onUpdate("sync", e.target.value as SyncMode)}
                >
                  <MenuItem value="inline">Inline (during the upload)</MenuItem>
                  <MenuItem value="background">Background queue</MenuItem>
                  <MenuItem value="tee">Tee (every store at once)</MenuItem>
                </Select>
              </FormControl>
            </Explained>
          </Box>
          {reuploadMirror && filesystem.sync === "inline" && (
            <Alert severity="warning" sx={{ mb: 1 }}>
              One of the mirrors needs every file sent again. With Inline, each
              upload waits for that, and some programs give up. Background is
              the better choice here.
            </Alert>
          )}
          <Explained id="readParallel">
            <FormControlLabel
              label="Download from several stores at once"
              control={
                <Checkbox
                  checked={filesystem.read_parallel}
                  onChange={(e) => onUpdate("read_parallel", e.target.checked)}
                />
              }
            />
          </Explained>
          {filesystem.read_parallel && (
            <>
              <Explained id="readSources">
                <FormControl size="small" sx={{ minWidth: { xs: "100%", sm: 300 }, mb: 1 }}>
                  <InputLabel>Stores taking part (empty: all)</InputLabel>
                  <Select
                    multiple
                    value={filesystem.read_sources.filter((name) =>
                      [filesystem.primary, ...filesystem.mirrors].includes(name)
                    )}
                    label="Stores taking part (empty: all)"
                    input={<OutlinedInput label="Stores taking part (empty: all)" />}
                    onChange={(e) =>
                      onUpdate(
                        "read_sources",
                        (typeof e.target.value === "string"
                          ? e.target.value.split(",")
                          : e.target.value) as string[]
                      )
                    }
                    renderValue={(selected) => (
                      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
                        {(selected as string[]).map((value) => (
                          <Chip key={value} label={value} size="small" />
                        ))}
                      </Box>
                    )}
                  >
                    {namedStores
                      .filter((s) =>
                        [filesystem.primary, ...filesystem.mirrors].includes(s.name)
                      )
                      .map((store) => (
                        <MenuItem key={store.name} value={store.name}>
                          {storeLabel(store)}
                        </MenuItem>
                      ))}
                  </Select>
                </FormControl>
              </Explained>
            </>
          )}
          {cacheEnabled && (
            <>
              <Explained id="writeAck">
                <FormControl size="small" sx={{ minWidth: { xs: "100%", sm: 260 }, mb: 1 }}>
                  <InputLabel>Write acknowledgement</InputLabel>
                  <Select
                    value={filesystem.write_ack}
                    label="Write acknowledgement"
                    disabled={filesystem.strict}
                    onChange={(e) =>
                      onUpdate("write_ack", e.target.value as WriteAck)
                    }
                  >
                    <MenuItem value="primary">
                      When the primary store has the file
                    </MenuItem>
                    <MenuItem value="cache">
                      When the local cache has the file (write-back)
                    </MenuItem>
                  </Select>
                </FormControl>
              </Explained>
            </>
          )}
          <Explained id="strict">
            <FormControlLabel
              label="Strict: an upload fails when a copy fails"
              control={
                <Checkbox
                  checked={filesystem.strict}
                  disabled={filesystem.sync !== "inline"}
                  onChange={(e) => onUpdate("strict", e.target.checked)}
                />
              }
            />
          </Explained>
          {needsSharedStore && (
            <Explained id="allowSharedStore">
              <FormControlLabel
                label="Allow a mirror that is the primary of another file system"
                control={
                  <Checkbox
                    checked={filesystem.allow_shared_store}
                    onChange={(e) =>
                      onUpdate("allow_shared_store", e.target.checked)
                    }
                  />
                }
              />
            </Explained>
          )}
        </>
      )}
    </Box>
  );
}
