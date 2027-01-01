import { ContentCopy, Download } from "@mui/icons-material";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useEffect, useState } from "react";
import { ConfigTextField } from "./ConfigTextField";
import {
  composeText,
  ENGINE_LOG_FILES,
  ENGINE_LOG_MB,
  engineLogYaml,
  LOG_DEFAULTS,
  logContainerYaml,
  LogSettings,
  logSettingsError,
} from "../log-container";
import { LogFilesField } from "./LogFilesField";
import { DOCKERHUB_HAS_TAG, IMAGE_TAG, IS_PREVIEW_IMAGE } from "../../lib/coordinates";

type PathStyle = "unix" | "windows";
type Variant = "run" | "compose";
type Registry = "dockerhub" | "ghcr";
type Engine = "docker" | "podman";

interface DockerRunPanelProps {
  // Docker Hub image without a tag, e.g. "vulcanosoftware/vulquantafs".
  image: string;
  // GHCR image without a tag, e.g. "ghcr.io/vulcanosoftware/vulquantafs/vulquantafs".
  ghcrImage: string;
  // Container name and the directory the image reads its config from.
  containerName: string;
  dataDir: string;
  // Directory name suggested on the host, e.g. ".vulquantafs".
  hostDirName: string;
  // Ports to publish, container port = host port.
  ports: number[];
  // Environment variables passed through from the shell (-e NAME).
  envVars: string[];
  // A proxy runs on the Docker host: map host.docker.internal to it (Docker
  // Desktop has the name already; on Linux it needs host-gateway).
  hostGateway?: boolean;
}

// Memory limit the generated command starts with. A bulk upload of 20,000
// files plus a few 1-10 GB streams peaked at 2.8 GiB; without a limit the
// kernel kills the whole host's biggest process instead of just this one.
const DEFAULT_MEMORY_LIMIT = "3g";
const MEMORY_LIMIT_PATTERN = /^[1-9][0-9]*(\.[0-9]+)?[bkmg]$/i;

const LOG_FILE = "vulquantafslog.txt";

const defaultHostPath = (style: PathStyle, dirName: string): string =>
  style === "windows"
    ? `C:\\Users\\user\\${dirName}`
    : `/home/user/${dirName}`;

const defaultLogDir = (style: PathStyle): string =>
  style === "windows" ? "D:\\vulquantafs-logs" : "/mnt/usb/vulquantafs-logs";

const saveTextFile = (name: string, text: string) => {
  const url = URL.createObjectURL(new Blob([text], { type: "text/yaml" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
};

// The docker or podman run command, or the docker-compose.yml, for the
// config the form describes: one published port each, the data directory
// mounted where the image expects it and the passphrase variable passed
// through when encryption reads one.
export function DockerRunPanel({
  image,
  ghcrImage,
  containerName,
  dataDir,
  hostDirName,
  ports,
  envVars,
  hostGateway = false,
}: DockerRunPanelProps) {
  const [variant, setVariant] = useState<Variant>("run");
  const [registry, setRegistry] = useState<Registry>(
    DOCKERHUB_HAS_TAG ? "dockerhub" : "ghcr"
  );
  const [engine, setEngine] = useState<Engine>("docker");
  const [pathStyle, setPathStyle] = useState<PathStyle>("unix");
  const [hostPath, setHostPath] = useState(defaultHostPath("unix", hostDirName));
  const [detached, setDetached] = useState(false);
  // The image runs as the unprivileged "vulquantafs" user; root is an opt-in
  // override for host directories it cannot read or write.
  const [asRoot, setAsRoot] = useState(false);
  // Attached runs only: a detached container's output goes to the engine's
  // logs, so there is nothing to tee.
  const [logToFile, setLogToFile] = useState(false);
  const [logFiles, setLogFiles] = useState(false);
  const [log, setLog] = useState<LogSettings>({
    dir: defaultLogDir("unix"),
    ...LOG_DEFAULTS,
  });
  // Off by default: logs the memory use every minute and, when it grows
  // large, what holds it. Only useful while chasing a memory problem.
  const [memoryMonitor, setMemoryMonitor] = useState(false);
  const [memoryTracing, setMemoryTracing] = useState(false);
  const [memoryLimit, setMemoryLimit] = useState(DEFAULT_MEMORY_LIMIT);
  const [copied, setCopied] = useState(false);

  const engineName = engine === "podman" ? "Podman" : "Docker";

  // Pick the path style of the visitor's machine once, on the client.
  useEffect(() => {
    if (window.navigator.userAgent.includes("Windows")) {
      setPathStyle("windows");
      setHostPath(defaultHostPath("windows", hostDirName));
      setLog((current) => ({ ...current, dir: defaultLogDir("windows") }));
    }
  }, [hostDirName]);

  const changeStyle = (style: PathStyle | null) => {
    if (!style) return;
    setPathStyle(style);
    setHostPath(defaultHostPath(style, hostDirName));
    setLog((current) => ({ ...current, dir: defaultLogDir(style) }));
  };

  const uniquePorts = Array.from(new Set(ports.filter((p) => p > 0)));
  const selectedImage = registry === "ghcr" ? ghcrImage : image;
  // Empty or malformed means no limit, so a half-typed value never reaches
  // the command.
  const memory = MEMORY_LIMIT_PATTERN.test(memoryLimit.trim())
    ? memoryLimit.trim().toLowerCase()
    : null;

  // Compose only: a second container writes the log files.
  const composeLogs = variant === "compose" && engine === "docker" && logFiles;
  const logError = composeLogs ? logSettingsError(log) : null;

  const runCommand = [
    `${engine} run`,
    detached ? "-d --restart unless-stopped" : "-it",
    "--pull=always",
    `--name ${containerName}`,
    // Without a limit the engine keeps all output there ever was.
    engine === "podman"
      ? `--log-driver=k8s-file --log-opt max-size=${ENGINE_LOG_MB}m`
      : `--log-driver=json-file --log-opt max-size=${ENGINE_LOG_MB}m --log-opt max-file=${ENGINE_LOG_FILES}`,
    ...(asRoot ? ["--user root"] : []),
    ...(memory ? [`--memory=${memory} --memory-swap=${memory}`] : []),
    "-e MALLOC_ARENA_MAX=2",
    ...(memoryMonitor ? ["-e VULQUANTAFS_MEMORY_MONITOR=1"] : []),
    ...(memoryMonitor && memoryTracing ? ["-e VULQUANTAFS_TRACEMALLOC=1"] : []),
    ...uniquePorts.map((p) => `-p ${p}:${p}`),
    ...(hostGateway ? ["--add-host=host.docker.internal:host-gateway"] : []),
    ...envVars.map((name) => `-e ${name}`),
    `-v "${hostPath}:${dataDir}"`,
    `${selectedImage}:${IMAGE_TAG}`,
    ...(logToFile && !detached ? [`2>&1 | tee ${LOG_FILE}`] : []),
  ].join(" ");

  // Compose reads the passphrase from a .env file next to it, so the
  // value never sits in the compose file itself.
  const composeFile = [
    "services:",
    `  ${containerName}:`,
    `    image: ${selectedImage}:${IMAGE_TAG}`,
    `    container_name: ${containerName}`,
    ...(asRoot ? ["    user: root"] : []),
    "    pull_policy: always",
    "    restart: unless-stopped",
    ...(composeLogs && !logError
      ? [
          "    depends_on:",
          `      ${containerName}-logs:`,
          "        condition: service_healthy",
        ]
      : []),
    ...engineLogYaml(engine),
    ...(memory
      ? [`    mem_limit: ${memory}`, `    memswap_limit: ${memory}`]
      : []),
    ...(uniquePorts.length > 0
      ? ["    ports:", ...uniquePorts.map((p) => `      - "${p}:${p}"`)]
      : []),
    ...(hostGateway
      ? ["    extra_hosts:", '      - "host.docker.internal:host-gateway"']
      : []),
    "    environment:",
    '      MALLOC_ARENA_MAX: "2"',
    ...(memoryMonitor ? ['      VULQUANTAFS_MEMORY_MONITOR: "1"'] : []),
    ...(memoryMonitor && memoryTracing
      ? ['      VULQUANTAFS_TRACEMALLOC: "1"']
      : []),
    ...envVars.map((name) => `      ${name}: \${${name}}`),
    "    volumes:",
    `      - ${composeText(`${hostPath}:${dataDir}`)}`,
    ...(composeLogs && !logError ? logContainerYaml(containerName, log) : []),
    "",
  ].join("\n");

  const composeUpCommand =
    engine === "podman" ? "podman-compose up -d" : "docker compose up -d";

  const text = variant === "run" ? runCommand : composeFile;

  const copy = () => {
    navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  };

  return (
    <Box>
      <Typography variant="h6" gutterBottom>
        Docker / Podman
      </Typography>
      {IS_PREVIEW_IMAGE && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          These commands run the image <code>{IMAGE_TAG}</code>, built from unreviewed pull
          request code. It gets full access to the mounted directory and to any passphrase you
          pass in. Point it at a copy or a test directory, not your production data. The image is
          built separately from this page; if the pull fails, wait a few minutes (see the pull
          request comment for its status).
          {!DOCKERHUB_HAS_TAG && " Preview images of this repository are only on GHCR."}
        </Alert>
      )}
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        Put the downloaded config.yaml into the directory below; the
        sessions, the salt and the cache are written next to it.
      </Typography>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2, mb: 2 }}>
        <ToggleButtonGroup
          value={variant}
          exclusive
          onChange={(_, value: Variant | null) => value && setVariant(value)}
          size="small"
        >
          <ToggleButton value="run">{engine} run</ToggleButton>
          <ToggleButton value="compose">{engine} compose</ToggleButton>
        </ToggleButtonGroup>
      </Box>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2, mb: 2 }}>
        <Typography variant="body2" color="text.secondary">
          Engine:
        </Typography>
        <ToggleButtonGroup
          value={engine}
          exclusive
          onChange={(_, value: Engine | null) => value && setEngine(value)}
          size="small"
        >
          <ToggleButton value="docker">Docker</ToggleButton>
          <ToggleButton value="podman">Podman</ToggleButton>
        </ToggleButtonGroup>
      </Box>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2, mb: 2 }}>
        <Typography variant="body2" color="text.secondary">
          Registry:
        </Typography>
        <ToggleButtonGroup
          value={registry}
          exclusive
          onChange={(_, value: Registry | null) => value && setRegistry(value)}
          size="small"
        >
          <ToggleButton value="dockerhub" disabled={!DOCKERHUB_HAS_TAG}>
            Docker Hub
          </ToggleButton>
          <ToggleButton value="ghcr">GHCR</ToggleButton>
        </ToggleButtonGroup>
      </Box>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 2, mb: 2 }}>
        <Typography variant="body2" color="text.secondary">
          Path Style:
        </Typography>
        <ToggleButtonGroup
          value={pathStyle}
          exclusive
          onChange={(_, style) => changeStyle(style)}
          size="small"
        >
          <ToggleButton value="unix">Unix</ToggleButton>
          <ToggleButton value="windows">Windows</ToggleButton>
        </ToggleButtonGroup>
      </Box>
      <ConfigTextField
        label="Directory of config.yaml"
        value={hostPath}
        onChange={(e) => setHostPath(e.target.value)}
        width="100%"
        sx={{ mb: 1 }}
      />
      {variant === "run" && (
        <FormControlLabel
          label={`Run in the background and restart with ${engineName}`}
          control={
            <Checkbox
              checked={detached}
              onChange={(e) => setDetached(e.target.checked)}
              size="small"
            />
          }
          sx={{ mb: 1 }}
        />
      )}
      <FormControlLabel
        label="Run the container as root"
        control={
          <Checkbox
            checked={asRoot}
            onChange={(e) => setAsRoot(e.target.checked)}
            size="small"
          />
        }
        sx={{ mb: asRoot ? 0 : 1 }}
      />
      {asRoot && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          The image runs as the unprivileged user &quot;vulquantafs&quot; by default; root
          is only needed when it cannot read or write the directory mounted
          below (a warning about permissions in the container logs).
        </Typography>
      )}
      <ConfigTextField
        label="Memory limit (empty for none)"
        value={memoryLimit}
        onChange={(e) => setMemoryLimit(e.target.value)}
        width="100%"
        sx={{ mb: 1 }}
      />
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
        Caps the container so that running out of memory stops only this
        container, not the host. Streaming files of several GB at once needs
        more than a plain upload of many small ones; raise it if the container
        is killed (exit code 137). Examples: 3g, 512m.
      </Typography>
      <FormControlLabel
        control={
          <Checkbox
            checked={memoryMonitor}
            onChange={(e) => {
              setMemoryMonitor(e.target.checked);
              if (!e.target.checked) setMemoryTracing(false);
            }}
          />
        }
        label="Log memory use (one line per minute, plus a breakdown when it grows large)"
      />
      {memoryMonitor && (
        <FormControlLabel
          control={
            <Checkbox
              checked={memoryTracing}
              onChange={(e) => setMemoryTracing(e.target.checked)}
            />
          }
          label="Also record where memory is allocated (slower, for diagnosing a leak)"
        />
      )}
      {variant === "run" && !detached && (
        <>
          <FormControlLabel
            label="Log to txt file"
            control={
              <Checkbox
                checked={logToFile}
                onChange={(e) => setLogToFile(e.target.checked)}
                size="small"
              />
            }
            sx={{ mb: 1 }}
          />
          {logToFile && (
            <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
              Pipes the container output through <code>tee</code> into
              <code> {LOG_FILE}</code> in the directory the command runs
              from; the log still shows in the terminal. The file has no size
              limit: choose compose for log files that are split and cleaned up.
            </Typography>
          )}
        </>
      )}
      {variant === "compose" && engine === "docker" && (
        <LogFilesField
          enabled={logFiles}
          onEnabledChange={setLogFiles}
          log={log}
          onChange={(change) => setLog((current) => ({ ...current, ...change }))}
          error={logError}
        />
      )}
      {variant === "compose" && engine === "podman" && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          Writing the log to files of your own is available for Docker only.
        </Typography>
      )}
      <Box
        sx={{
          bgcolor: "rgba(10, 16, 30, 0.8)",
          color: "grey.100",
          p: 2,
          borderRadius: 2,
          border: "1px solid rgba(var(--dcfs-accent-rgb), 0.25)",
        }}
      >
        <Typography
          variant="body2"
          component="code"
          sx={{
            display: "block",
            whiteSpace: variant === "run" ? "normal" : "pre",
            wordBreak: "break-all",
            fontFamily: "monospace",
            fontSize: "0.75rem",
            overflowX: "auto",
          }}
        >
          {text}
        </Typography>
        <Box sx={{ display: "flex", gap: 1, mt: 1 }}>
          <Button
            size="small"
            startIcon={<ContentCopy />}
            onClick={copy}
            sx={{ color: "grey.400" }}
          >
            {copied ? "Copied" : variant === "run" ? "Copy Command" : "Copy"}
          </Button>
          {variant === "compose" && (
            <Button
              size="small"
              startIcon={<Download />}
              onClick={() => saveTextFile("docker-compose.yml", composeFile)}
              sx={{ color: "grey.400" }}
            >
              Download docker-compose.yml
            </Button>
          )}
        </Box>
      </Box>
      {variant === "compose" && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          Start it with <code>{composeUpCommand}</code> from the directory
          that holds the file.
        </Typography>
      )}
      {envVars.length > 0 && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {variant === "run" ? (
            <>
              Export{" "}
              {envVars.map((name, i) => (
                <span key={name}>
                  {i > 0 ? " and " : ""}
                  <code>{name}</code>
                </span>
              ))}{" "}
              in the shell first; {engineName} passes the value through
              without it appearing in the command.
            </>
          ) : (
            <>
              Put{" "}
              {envVars.map((name, i) => (
                <span key={name}>
                  {i > 0 ? " and " : ""}
                  <code>{name}=...</code>
                </span>
              ))}{" "}
              into a <code>.env</code> file next to the compose file and keep
              that file out of version control.
            </>
          )}
        </Typography>
      )}
    </Box>
  );
}
